import os
import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

# TARGET_ASPECT_RATIO = 55.0 / 85.0
# MIN_AREA_PERCENT = 0.25


TARGET_ASPECT_RATIOS = [
    55.0 / 85.0,  # ~0.647 (55x85mm)
    54.0 / 90.0,  # 0.600 (90x54mm)
]

def order_points(pts):
    rect = np.zeros((4, 2), dtype="float32")
    s = pts.sum(axis=1)
    rect[0] = pts[np.argmin(s)]
    rect[2] = pts[np.argmax(s)]
    diff = np.diff(pts, axis=1)
    rect[1] = pts[np.argmin(diff)]
    rect[3] = pts[np.argmax(diff)]
    return rect


def four_point_transform(image, pts):
    rect = order_points(pts)
    (tl, tr, br, bl) = rect
    width_a = np.linalg.norm(br - bl)
    width_b = np.linalg.norm(tr - tl)
    max_w = max(int(width_a), int(width_b))
    height_a = np.linalg.norm(tr - br)
    height_b = np.linalg.norm(tl - bl)
    max_h = max(int(height_a), int(height_b))
    dst = np.array(
        [[0, 0], [max_w - 1, 0], [max_w - 1, max_h - 1], [0, max_h - 1]],
        dtype="float32",
    )
    m = cv2.getPerspectiveTransform(rect, dst)
    return cv2.warpPerspective(image, m, (max_w, max_h))


def apply_white_balance(bgr_img, max_gain=1.35):
    h, w = bgr_img.shape[:2]
    corner_h = max(1, int(h * 0.12))
    corner_w = max(1, int(w * 0.12))

    corners = {
        "tl": bgr_img[0:corner_h, 0:corner_w],
        "tr": bgr_img[0:corner_h, w - corner_w : w],
        "bl": bgr_img[h - corner_h : h, 0:corner_w],
        "br": bgr_img[h - corner_h : h, w - corner_w : w],
    }

    corner_means = []
    for patch in corners.values():
        b_m = float(np.mean(patch[:, :, 0]))
        g_m = float(np.mean(patch[:, :, 1]))
        r_m = float(np.mean(patch[:, :, 2]))
        corner_means.append((b_m + g_m + r_m) / 3.0)

    median_brightness = float(np.median(corner_means))
    target_is_white = median_brightness > 127.5

    if target_is_white:
        best_bg = max(corners.values(), key=lambda p: float(np.mean(p)))
    else:
        best_bg = min(corners.values(), key=lambda p: float(np.mean(p)))

    avg_b = float(np.mean(best_bg[:, :, 0]))
    avg_g = float(np.mean(best_bg[:, :, 1]))
    avg_r = float(np.mean(best_bg[:, :, 2]))

    result = bgr_img.astype(np.float32)

    if target_is_white and avg_b > 0 and avg_g > 0 and avg_r > 0:
        avg_all = (avg_b + avg_g + avg_r) / 3.0
        gain_b = np.clip(avg_all / avg_b, 1.0 / max_gain, max_gain)
        gain_g = np.clip(avg_all / avg_g, 1.0 / max_gain, max_gain)
        gain_r = np.clip(avg_all / avg_r, 1.0 / max_gain, max_gain)

        result[:, :, 0] *= gain_b
        result[:, :, 1] *= gain_g
        result[:, :, 2] *= gain_r

    return np.clip(result, 0, 255).astype(np.uint8)


def _refine_white_borders(warped_bgr, bg_thresh=198, max_trim_ratio=0.28):
    """Trim outer bright scan/table margins along top, bottom, left, and right."""
    h, w = warped_bgr.shape[:2]
    gray = cv2.cvtColor(warped_bgr, cv2.COLOR_BGR2GRAY)

    row_p = np.percentile(gray, 60, axis=1)
    col_p = np.percentile(gray, 60, axis=0)

    max_y = int(h * max_trim_ratio)
    max_x = int(w * max_trim_ratio)

    top = 0
    while top < max_y and row_p[top] > bg_thresh:
        top += 1

    bottom = h - 1
    while bottom > h - 1 - max_y and row_p[bottom] > bg_thresh:
        bottom -= 1

    left = 0
    while left < max_x and col_p[left] > bg_thresh:
        left += 1

    right = w - 1
    while right > w - 1 - max_x and col_p[right] > bg_thresh:
        right -= 1

    if (bottom - top) > int(h * 0.62) and (right - left) > int(w * 0.62):
        return warped_bgr[top : bottom + 1, left : right + 1]
    return warped_bgr


def crop_card(image_input, debug_dir=None, inset_ratio=0.95):
    img = cv2.imread(image_input) if isinstance(image_input, str) else image_input
    if img is None:
        raise ValueError("Unable to read image for cropping")

    h, w = img.shape[:2]
    img_area = h * w

    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)
    border_w = max(5, int(min(h, w) * 0.03))
    border_pixels = np.concatenate(
        [
            lab[:border_w, :, :].reshape(-1, 3),
            lab[-border_w:, :, :].reshape(-1, 3),
            lab[:, :border_w, :].reshape(-1, 3),
            lab[:, -border_w:, :].reshape(-1, 3),
        ],
        axis=0,
    )
    bg_lab = np.median(border_pixels, axis=0)

    dist = np.linalg.norm(lab - bg_lab, axis=2)
    dist_u8 = np.clip(dist * 3.0, 0, 255).astype(np.uint8)
    dist_blur = cv2.GaussianBlur(dist_u8, (7, 7), 0)

    otsu_val, _ = cv2.threshold(dist_blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    thresh_val = max(12, min(otsu_val * 0.55, 48))
    _, color_mask = cv2.threshold(dist_blur, thresh_val, 255, cv2.THRESH_BINARY)

    # 2. Clean edge channel: blur out paper/glare grain, use Canny, and drop small speckles
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    gray_smooth = cv2.GaussianBlur(gray, (9, 9), 0)
    canny = cv2.Canny(gray_smooth, 45, 130)
    canny = cv2.dilate(canny, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3)), iterations=1)

    canny[:border_w, :] = 0
    canny[-border_w:, :] = 0
    canny[:, :border_w] = 0
    canny[:, -border_w:] = 0

    # Keep only elongated/significant edge components, drop speckled glare noise
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(canny, connectivity=8)
    edge_mask = np.zeros_like(canny)
    min_edge_len = max(40, int(min(h, w) * 0.08))
    for lbl in range(1, num_labels):
        ew = stats[lbl, cv2.CC_STAT_WIDTH]
        eh = stats[lbl, cv2.CC_STAT_HEIGHT]
        earea = stats[lbl, cv2.CC_STAT_AREA]
        if max(ew, eh) >= min_edge_len and earea >= min_edge_len:
            edge_mask[labels == lbl] = 255


    mask = cv2.bitwise_or(color_mask, edge_mask)
    open_k = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
    close_k = cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, open_k, iterations=1)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, close_k, iterations=1)


    # Combine clean color mask and speckle-free edge mask
    mask = cv2.bitwise_or(color_mask, edge_mask)
    open_k = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
    close_k = cv2.getStructuringElement(cv2.MORPH_RECT, (13, 13))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, open_k, iterations=1)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, close_k, iterations=2)


    if debug_dir:
        os.makedirs(debug_dir, exist_ok=True)
        cv2.imwrite(os.path.join(debug_dir, "diag_dist.jpg"), dist_blur)
        cv2.imwrite(os.path.join(debug_dir, "diag_edge.jpg"), edge_mask)
        cv2.imwrite(os.path.join(debug_dir, "diag_mask.jpg"), mask)

    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best_rect = None
    best_score = float("inf")
    img_cx, img_cy = w * 0.5, h * 0.5
    diag_norm = max((w**2 + h**2) ** 0.5, 1.0)

    if contours:
        for c in contours:
            area = cv2.contourArea(c)
            hull = cv2.convexHull(c)
            rect = cv2.minAreaRect(hull)
            (cx, cy), (box_w, box_h), _ = rect
            if box_w < 50 or box_h < 50:
                continue

            ratio = min(box_w, box_h) / max(box_w, box_h)
            rect_area = box_w * box_h
            rectangularity = area / max(rect_area, 1.0)
            area_ratio = area / img_area

            if debug_dir:
                print(
                    f"[CAND] area_ratio={area_ratio:.2f}, w={box_w:.0f}, h={box_h:.0f}, "
                    f"ratio={ratio:.3f}, rect={rectangularity:.2f}"
                )

            if not (0.12 <= area_ratio <= 0.90):
                continue
            if not (0.48 <= ratio <= 0.82):
                continue

            aspect_err = min(abs(ratio - r) for r in TARGET_ASPECT_RATIOS)
            center_dist = (((cx - img_cx) ** 2 + (cy - img_cy) ** 2) ** 0.5) / diag_norm
            size_penalty = max(0.0, area_ratio - 0.72) * 3.0
            score = (
                aspect_err * 2.2
                + (1.0 - rectangularity) * 1.2
                + center_dist * 1.0
                + size_penalty
            )
            if score < best_score:
                best_score = score
                best_rect = rect

    card_crop = None
    if best_rect is not None:
        pts = cv2.boxPoints(best_rect).astype("float32")
        center = np.mean(pts, axis=0)
        trimmed = center + (pts - center) * inset_ratio
        trimmed[:, 0] = np.clip(trimmed[:, 0], 0, w - 1)
        trimmed[:, 1] = np.clip(trimmed[:, 1], 0, h - 1)

        warped = four_point_transform(img, trimmed)
        if warped.shape[1] > warped.shape[0]:
            warped = cv2.rotate(warped, cv2.ROTATE_90_CLOCKWISE)
        card_crop = _refine_white_borders(warped, bg_thresh=198, max_trim_ratio=0.28)
    else:
        print("[WARN] No valid card contour found; falling back to center crop.")
        raw_ratio = min(w, h) / max(w, h)
        target_aspect = min(
            TARGET_ASPECT_RATIOS, key=lambda r: abs(r - raw_ratio)
        )
        if (w / h) > target_aspect:
            crop_h = int(h * 0.85)
            crop_w = int(crop_h * target_aspect)
        else:
            crop_w = int(w * 0.85)
            crop_h = int(crop_w / target_aspect)
        start_x = max(0, (w - crop_w) // 2)
        start_y = max(0, (h - crop_h) // 2)
        card_crop = img[start_y : start_y + crop_h, start_x : start_x + crop_w]

    if card_crop.shape[1] > card_crop.shape[0]:
        card_crop = cv2.rotate(card_crop, cv2.ROTATE_90_CLOCKWISE)

    return card_crop


def apply_watermark(bgr_image, watermark_text="VVS ARCHIVE"):
    output_height, output_width = bgr_image.shape[:2]

    rgb = cv2.cvtColor(bgr_image, cv2.COLOR_BGR2RGB)
    base_img = Image.fromarray(rgb).convert("RGBA")
    watermark_layer = Image.new("RGBA", (output_width, output_height), (0, 0, 0, 0))

    font_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "DejaVuSans-Bold.ttf"
    )
    font_size = max(30, int(output_height * 0.01))
    try:
        font = ImageFont.truetype(font_path, font_size)
    except IOError:
        font = ImageFont.load_default()

    dummy_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    bbox = dummy_draw.textbbox((0, 0), watermark_text, font=font)
    text_w, text_h = bbox[2] - bbox[0], bbox[3] - bbox[1]

    padding, stamp_w, stamp_h = 20, text_w + 40, text_h + 40
    stamp = Image.new("RGBA", (stamp_w, stamp_h), (0, 0, 0, 0))
    stamp_draw = ImageDraw.Draw(stamp)
    stamp_draw.text(
        (padding + 1, padding + 1), watermark_text, fill=(0, 0, 0, 50), font=font
    )
    stamp_draw.text(
        (padding, padding), watermark_text, fill=(255, 255, 255, 50), font=font
    )

    rotated_stamp = stamp.rotate(45, resample=Image.BICUBIC, expand=True)
    rw, rh = rotated_stamp.size

    for y in range(-rh, output_height + rh, int(rh * 0.95)):
        row_offset = (rw // 2) if ((y // int(rh * 0.95)) % 2 == 1) else 0
        for x in range(-rw + row_offset, output_width + rw, int(rw * 0.95)):
            watermark_layer.alpha_composite(rotated_stamp, (x, y))

    return Image.alpha_composite(base_img, watermark_layer).convert("RGB")


def process_card_image(input_path, card_id, output_dir="public/cards"):
    try:
        raw_img = cv2.imread(input_path)
        if raw_img is None:
            raise ValueError(f"Unable to read image at: {input_path}")

        balanced_bgr = apply_white_balance(raw_img)
        cropped_bgr = crop_card(balanced_bgr)

        alpha = 1.1
        beta = 15
        bright_bgr = cv2.convertScaleAbs(cropped_bgr, alpha=alpha, beta=beta)

        standardized_bgr = cv2.resize(
            bright_bgr, (800, 1200), interpolation=cv2.INTER_LANCZOS4
        )
        final_pil = apply_watermark(standardized_bgr)

        os.makedirs(output_dir, exist_ok=True)
        output_path = os.path.join(output_dir, f"{card_id}.webp")
        final_pil.save(output_path, "WEBP", quality=85)
        return f"./cards/{card_id}.webp"
    except Exception as e:
        print(f"Error processing card image {card_id}: {e}")
        return None