#!/usr/bin/env python3
"""TrackThirtyTwo 台帳 (Google Sheets) -> personal_data.json 変換スクリプト。

レースエンジニア v7 の「個人データ」を書き出すための道具です。
走行中に使うものではありません。週次レポートのタイミングなどで
うみ（または手動で）実行し、出来上がった personal_data.json を
プロジェクトフォルダに置くと、エンジニアがそれを読んで
セッション開始ブリーフィングや台帳比較に使います。

使い方:
    python3 export_ledger.py [--out personal_data.json]

読み取りは /opt/hatch/bin/hatch_gws_cli 経由（読み取り専用）。
台帳が読めない環境ではエラーで終了します（エンジニア本体の動作には
影響しません。personal_data.json が無い／古い場合は、v7 の台帳機能
だけが黙って無効になる設計です）。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

SPREADSHEET_ID = "1ACIKiSfQZ8xDnbrIsDbnsi2BKBRF_kZ4KKIaKfuKlzg"
GWS_CLI = "/opt/hatch/bin/hatch_gws_cli"

# コース名の短い読み上げ名と、iRacing側の正式名との対応付け用エイリアス。
# iRacing の WeekendInfo TrackDisplayName は台帳の表記と一致しないことが
# あるため、照合用のキーを多めに持たせる。
TRACK_INFO = {
    "Autódromo José Carlos Pace — Interlagos": ("インテルラゴス", ["interlagos", "jose carlos pace"]),
    "Interlagos": ("インテルラゴス", ["interlagos", "jose carlos pace"]),
    "Spa GP": ("スパ", ["spa", "francorchamps"]),
    "Suzuka GP": ("鈴鹿", ["suzuka"]),
    "Monza GP": ("モンツァ", ["monza"]),
    "Fuji Speedway": ("富士スピードウェイ", ["fuji"]),
    "Zandvoort CM.com": ("ザントフォールト", ["zandvoort"]),
    "Okayama": ("岡山", ["okayama"]),
}

# 車名の短い読み上げ名と照合用エイリアス。
CAR_INFO = [
    ("W13", "W13", ["w13"]),
    ("SF23", "SF23", ["sf23", "super formula"]),
    ("IR01", "IR01", ["ir01"]),
    ("FIA F4", "F4", ["f4", "formula 4", "fia f4"]),
    ("GT3 R", "ポルシェGT3", ["gt3 r", "gt3"]),
]


def read_sheet(range_: str) -> list[list[str]]:
    cmd = [GWS_CLI, "sheets", "+read", "--spreadsheet", SPREADSHEET_ID,
           "--range", range_]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"台帳の読み取りに失敗しました ({range_}): "
                           f"{proc.stderr.strip()[:300]}")
    data = json.loads(proc.stdout)
    values = data.get("values") or []
    return [[str(c) for c in row] for row in values]


def fnum(value: str):
    """'1.234' -> 1.234, '' -> None."""
    if value is None:
        return None
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def inum(value: str):
    n = fnum(value)
    return int(n) if n is not None else None


def rows_as_dicts(values: list[list[str]]) -> list[dict]:
    if not values:
        return []
    header = values[0]
    out = []
    for row in values[1:]:
        padded = row + [""] * (len(header) - len(row))
        out.append(dict(zip(header, padded)))
    return out


def natural_key(name: str):
    """'Turn 2' < 'Turn 10' のような自然順ソート用キー。"""
    parts = re.split(r"(\d+)", name or "")
    return [int(p) if p.isdigit() else p.lower() for p in parts]


def track_short_and_aliases(track: str) -> tuple[str, list[str]]:
    short, aliases = TRACK_INFO.get(track, (track, []))
    keys = list(aliases)
    if "—" in track:
        for part in track.split("—"):
            part = part.strip().lower()
            if part and part not in keys:
                keys.append(part)
    return short, keys


def car_short_and_aliases(car: str) -> tuple[str, list[str]]:
    lowered = (car or "").lower()
    for fragment, short, aliases in CAR_INFO:
        if fragment.lower() in lowered:
            return short, list(aliases)
    return car, []


def build() -> dict:
    sessions_raw = rows_as_dicts(read_sheet("iRacing_セッション!A1:P200"))
    corners_raw = rows_as_dicts(read_sheet("iRacing_コーナー!A1:L600"))

    corners_by_session: dict[str, list[dict]] = {}
    for row in corners_raw:
        sid = (row.get("セッションID") or "").strip()
        if not sid:
            continue
        corners_by_session.setdefault(sid, []).append({
            "name": (row.get("コーナー") or "").strip(),
            "advice": (row.get("指摘") or "").strip(),
            "type": (row.get("種類") or "").strip(),
            "loss_s": fnum(row.get("ロス（秒）")),
            "coasting_s": fnum(row.get("コースティング（秒）")),
            "corrections": inum(row.get("ステアリング修正回数")),
            "peak_g": fnum(row.get("ピークG")),
            "power_after_apex_s": fnum(row.get("エイペックス後のアクセル開始（秒）")),
            "memo": (row.get("指摘メモ") or "").strip(),
        })

    sessions = []
    for row in sessions_raw:
        sid = (row.get("セッションID") or "").strip()
        if not sid:
            continue
        track = (row.get("コース") or "").strip()
        car = (row.get("車両") or "").strip()
        corners = corners_by_session.get(sid, [])
        track_short, track_aliases = track_short_and_aliases(track)
        car_short, car_aliases = car_short_and_aliases(car)
        sessions.append({
            "session_id": inum(sid),
            "recorded_date": (row.get("記録日") or "").strip(),
            "track": track,
            "car": car,
            "track_short": track_short,
            "car_short": car_short,
            "track_aliases": track_aliases,
            "car_aliases": car_aliases,
            "best_lap": (row.get("ベストラップ") or "").strip(),
            "best_lap_s": fnum(row.get("ベスト（秒）")),
            "clean_laps": inum(row.get("クリーンラップ数")),
            "potential_s": fnum(row.get("伸びしろ合計（秒）")),
            "note": (row.get("備考") or "").strip(),
            "corners": corners,
            # キャリブレーション時の対応付け順序。台帳の行順はロス順なので、
            # コース上の順序として自然順ソートした名前リストを持たせる。
            # 名前付きコーナー（Spa等）では実順と異なる場合があるため、
            # その場合は corners_calibration.json を手で直す前提。
            "corner_order": [c["name"] for c in
                             sorted(corners, key=lambda c: natural_key(c["name"]))],
        })

    return {
        "version": 1,
        "source": "TrackThirtyTwo Coach ledger (Google Sheets)",
        "spreadsheet_id": SPREADSHEET_ID,
        "sessions": sessions,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="台帳 -> personal_data.json 変換")
    ap.add_argument("--out", default=str(Path(__file__).parent / "personal_data.json"),
                    help="出力先 (既定: このスクリプトと同じフォルダの personal_data.json)")
    args = ap.parse_args()
    data = build()
    out = Path(args.out)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    n_corners = sum(len(s["corners"]) for s in data["sessions"])
    print(f"personal_data.json を書き出しました: {out}")
    print(f"セッション {len(data['sessions'])}件 / コーナー {n_corners}件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
