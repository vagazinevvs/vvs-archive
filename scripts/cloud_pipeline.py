import json
import os
import re
import gspread
import requests
from google.oauth2.service_account import Credentials
from card_process import process_card_image


def _get_row_value(row: dict, *candidate_keys: str) -> str:
    """Lookup a field in a sheet record ignoring case and surrounding whitespace."""
    normalized = {str(k).strip().lower(): v for k, v in row.items()}
    for key in candidate_keys:
        val = normalized.get(key.strip().lower())
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return ""


def download_and_process_image(drive_url, save_filename, output_dir="public/cards"):
    if not drive_url or not str(drive_url).strip():
        return None

    match = re.search(r"(?:id=|/d/)([a-zA-Z0-9_-]+)", str(drive_url).strip())
    if not match:
        print(f"[DEBUG] URL match failed for: {drive_url}")
        return None

    file_id = match.group(1)
    download_url = f"https://lh3.googleusercontent.com/d/{file_id}"

    os.makedirs(output_dir, exist_ok=True)
    temp_path = f"temp_{file_id}.png"

    try:
        response = requests.get(download_url, stream=True, timeout=30)
        if response.status_code == 200:
            with open(temp_path, "wb") as f:
                for chunk in response.iter_content(1024):
                    f.write(chunk)

            local_img_path = process_card_image(
                temp_path, save_filename, output_dir=output_dir
            )
            if os.path.exists(temp_path):
                os.remove(temp_path)
            return local_img_path
        else:
            print(f"[DEBUG] Failed with status code {response.status_code}")
    except Exception as e:
        print(f"[DEBUG] Exception caught while processing image: {e}")
        if os.path.exists(temp_path):
            os.remove(temp_path)
    return None


def _ensure_back_image_header(cards_sheet):
    """Ensure the 'cards' worksheet header row includes 'backImageUrl'."""
    headers = cards_sheet.row_values(1)
    if headers and "backImageUrl" not in [h.strip() for h in headers]:
        cards_sheet.update_cell(1, len(headers) + 1, "backImageUrl")
        print("Added 'backImageUrl' header to 'cards' worksheet.")


def run_cloud_pipeline():
    sa_key = os.environ.get("GCP_SA_KEY")
    spreadsheet_id = os.environ.get("SPREADSHEET_ID")

    if not sa_key or not spreadsheet_id:
        print("Missing cloud credentials.")
        return

    creds = Credentials.from_service_account_info(
        json.loads(sa_key),
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    client = gspread.authorize(creds)
    spreadsheet = client.open_by_key(spreadsheet_id)

    cards_sheet = spreadsheet.worksheet("cards")
    _ensure_back_image_header(cards_sheet)
    cards_records = cards_sheet.get_all_records()
    existing_ids = {str(row.get("id")) for row in cards_records}

    # Source 1: Backfill local public/cards.json entries into the spreadsheet
    local_json_path = "public/cards.json"
    if os.path.exists(local_json_path):
        try:
            with open(local_json_path, "r", encoding="utf-8") as f:
                local_cards = json.load(f)

            new_rows_from_local = []
            for card in local_cards:
                card_id = str(card.get("id", ""))
                if card_id and card_id not in existing_ids:
                    raw_members = card.get("member", "")
                    member_str = (
                        ", ".join(raw_members)
                        if isinstance(raw_members, list)
                        else str(raw_members)
                    )

                    new_rows_from_local.append(
                        [
                            card_id,
                            card.get("era", ""),
                            member_str,
                            card.get("category", ""),
                            str(card.get("name", "")),
                            card.get("imageUrl", ""),
                            card.get("backImageUrl", ""),
                        ]
                    )
                    existing_ids.add(card_id)
                    print(f"📤 補登本地卡片 ID '{card_id}' 至試算表")

            if new_rows_from_local:
                cards_sheet.append_rows(new_rows_from_local)
                print(
                    f"成功從 public/cards.json 補登 {len(new_rows_from_local)} 筆至試算表。"
                )
        except Exception as e:
            print(f"Notice: Failed to process public/cards.json ({e}).")

    # Source 2: Process incoming upload requests from the 'submit' sheet
    try:
        submit_sheet = spreadsheet.worksheet("submit")
        submit_records = submit_sheet.get_all_records()
        new_rows_from_submit = []

        submit_headers = submit_sheet.row_values(1)
        normalized_headers = [h.strip().lower() for h in submit_headers]
        status_col_idx = (
            normalized_headers.index("status") + 1
            if "status" in normalized_headers
            else None
        )

        for idx, row in enumerate(submit_records, start=2):
            status = _get_row_value(row, "status").lower()
            card_id = _get_row_value(row, "id")

            if status == "process" and card_id:
                if card_id in existing_ids:
                    if status_col_idx:
                        submit_sheet.update_cell(idx, status_col_idx, "rejected")
                        print(
                            f"Card ID '{card_id}' already exists. Marked row {idx} as 'rejected'."
                        )
                else:
                    front_url = _get_row_value(row, "photo")
                    back_url = _get_row_value(row, "photo (back)", "photo(back)", "back")

                    local_img_path = download_and_process_image(front_url, card_id)

                    if local_img_path:
                        back_img_path = ""
                        if back_url:
                            back_img_path = (
                                download_and_process_image(back_url, f"{card_id}-b")
                                or ""
                            )

                        raw_member = _get_row_value(row, "member")
                        standardized_member = ", ".join(
                            [
                                standardize_member_name(m)
                                for m in parse_members_python(raw_member)
                            ]
                        )

                        new_rows_from_submit.append(
                            [
                                card_id,
                                _get_row_value(row, "era"),
                                standardized_member,
                                _get_row_value(row, "category"),
                                _get_row_value(row, "name"),
                                local_img_path,
                                back_img_path,
                            ]
                        )
                        existing_ids.add(card_id)

                        if status_col_idx:
                            submit_sheet.update_cell(idx, status_col_idx, "archived")
                        print(
                            f"Successfully processed and archived submit card ID: {card_id}"
                        )
                    else:
                        print(f"Failed to fetch image for submit card ID: {card_id}")

        if new_rows_from_submit:
            cards_sheet.append_rows(new_rows_from_submit)
            print(
                f"成功從 submit 處理並追加 {len(new_rows_from_submit)} 筆至試算表。"
            )

    except Exception as e:
        print(f"Notice: 'submit' sheet processing failed ({e}).")

    # Sync full records from 'cards' worksheet back to public/cards.json
    try:
        all_records = cards_sheet.get_all_records()
        if all_records:
            for rec in all_records:
                if "name" in rec and rec["name"] is not None:
                    rec["name"] = str(rec["name"])
            os.makedirs("public", exist_ok=True)
            with open("public/cards.json", "w", encoding="utf-8") as f:
                json.dump(all_records, f, ensure_ascii=False, indent=2)
            print(
                f"💾 成功同步更新 public/cards.json，共 {len(all_records)} 筆資料。"
            )
    except Exception as e:
        print(f"Failed to update public/cards.json: {e}")


def parse_members_python(member_str):
    """
    Parse member input string from Google Sheets into a standardized list of members.
    Handles commas, slashes, or mixed delimiters.
    """
    if not member_str:
        return ["all"]

    raw_parts = re.split(r"[,/&]+", str(member_str))
    members = []

    for part in raw_parts:
        cleaned = part.strip()
        if cleaned:
            members.append(cleaned)

    return members if members else ["all"]


def standardize_member_name(member_name):
    """
    Map various spellings or aliases to standardized internal keys.
    """
    name_lower = member_name.lower()

    if any(k in name_lower for k in ["taehwan", "泰煥", "고태운", "taewoon"]):
        return "Taehwan"
    if any(k in name_lower for k in ["hyesung", "慧成", "박혜성"]):
        return "Hyesung"
    if any(k in name_lower for k in ["sungkook", "成國", "성국"]):
        return "Sungkook"
    if any(k in name_lower for k in ["gon", "原書", "이원서"]):
        return "Gon"
    if any(k in name_lower for k in ["yeongkwang", "泳光", "안영준", "yeonggwang"]):
        return "Yeongkwang"

    return member_name


if __name__ == "__main__":
    run_cloud_pipeline()