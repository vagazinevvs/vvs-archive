import os
import sys
from pathlib import Path
from card_process import process_card_image, crop_card
import cv2


def main():
    input_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("test_originals")
    out_dir = Path("test_output/cards")
    debug_root = Path("test_output/debug")

    out_dir.mkdir(parents=True, exist_ok=True)
    debug_root.mkdir(parents=True, exist_ok=True)

    if not input_dir.exists():
        print(f"找不到測試資料夾: {input_dir}")
        return

    exts = {".png", ".jpg", ".jpeg", ".webp"}
    files = sorted(
        [p for p in input_dir.iterdir() if p.is_file() and p.suffix.lower() in exts]
    )

    if not files:
        print(f"在 {input_dir} 內找不到圖片")
        return

    for img_path in files:
        card_id = img_path.stem
        img_debug_dir = debug_root / card_id

        # 1. Save intermediate crop and debug masks
        raw = cv2.imread(str(img_path))
        if raw is not None:
            cropped = crop_card(raw, debug_dir=str(img_debug_dir), inset_ratio=0.96)
            cv2.imwrite(str(debug_root / f"{card_id}_cropped.jpg"), cropped)

        # 2. Run full pipeline to generate final .webp
        result_path = process_card_image(
            str(img_path), card_id, output_dir=str(out_dir)
        )
        print(f"{card_id} -> {result_path}")


if __name__ == "__main__":
    main()