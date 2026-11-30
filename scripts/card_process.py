import os
import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

TARGET_ASPECT_RATIO = 55.0 / 85.0
MIN_AREA_PERCENT = 0.25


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


def _refine_white_borders(warped_bgr, bg_median_thresh=212, max_trim_ratio=0.22):
    """Trim outer white scan paper edges using per-row/col median brightness."""
    h, w = warped_bgr.shape[:2]
    gray = cv2.cvtColor(warped_bgr, cv2.COLOR_BGR2GRAY)

    row_med = np.median(gray, axis=1)
    col_med = np.median(gray, axis=0)

    max_y = int(h * max_trim_ratio)
    max_x = int(w * max_trim_ratio)

    top = 0
    while top < max_y and row_med[top] > bg_median_thresh:
        top += 1

    bottom = h - 1
    while bottom > h - 1 - max_y and row_med[bottom] > bg_median_thresh:
        bottom -= 1

    left = 0
    while left < max_x and col_med[left] > bg_median_thresh:
        left += 1

    right = w - 1
    while right > w - 1 - max_x and col_med[right] > bg_median_thresh:
        right -= 1

    if (bottom - top) > int(h * 0.65) and (right - left) > int(w * 0.65):
        return warped_bgr[top : bottom + 1, left : right + 1]
    return warped_bgr


def crop_card(image_input, debug_dir=None, inset_ratio=0.95):
    img = cv2.imread(image_input)