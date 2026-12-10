"""Driver Q&A: answer spoken/typed questions from the latest telemetry.

Intent matching is keyword based (Japanese + a few English words) so it is
fully testable offline and needs no API key. The recogniser only has to
produce text; everything after that lives here.

Example questions:
    燃料あと何周？ / タイヤどう？ / 前とのギャップは？ / 後ろは？
    順位は？ / ラップタイムは？ / ピットした方がいい？ / 残り何周？
    水温は？ / 状況を教えて（= summary）
"""
from __future__ import annotations

import re

from .engineer import ENGINE_FAULT_MASK, ERS_MODE_NAMES, RaceEngineer, format_lap_time
from .telemetry import CORNER_JA, Snapshot

# Order matters: more specific intents first.
INTENTS = [
    ("focus",    ("重点", "弱点", "気をつける", "focus")),
    ("sector",   ("セクター", "sector")),
    ("pit",      ("ピット", "給油", "pit")),
    ("fuel",     ("燃料", "ガソリン", "fuel")),
    ("compound", ("コンパウンド", "ソフト", "ミディアム", "ハード")),
    ("tire",     ("タイヤ", "tire", "tyre")),
    ("gap_behind", ("後ろ", "背後", "後続")),
    ("gap_ahead",  ("前", "ギャップ", "gap")),
    ("position", ("順位", "何位", "ポジション", "position")),
    ("lap_time", ("ラップ", "タイム", "lap")),
    ("laps_remain", ("残り", "あと何周", "何周")),
    ("ers",      ("ers", "バッテリー", "電池", "ハイブリッド", "デプロイ")),
    ("engine",   ("水温", "エンジン", "油圧", "オイル")),
    ("incident", ("インシデント", "incident", "ペナルティ")),
    ("summary",  ("状況", "全部", "サマリー", "教えて")),
]


def parse_intent(text: str) -> str:
    # Recognisers (especially the offline Japanese model) may insert
    # spaces between words; strip all whitespace before matching.
    t = re.sub(r"\s+", "", (text or "").lower())
    for name, keywords in INTENTS:
        if any(k.lower() in t for k in keywords):
            return name
    return "unknown"


def answer(text: str, snap: Snapshot | None, engineer: RaceEngineer) -> str:
    """One-sentence Japanese answer for a driver question."""
    if snap is None or not snap.is_connected:
        return "まだテレメトリに接続できていない。少し待って。"
    intent = parse_intent(text)

    if intent == "focus":
        # v7: answer from the TrackThirtyTwo ledger record, if any.
        try:
            text = engineer.personal_briefing(snap)
        except Exception:
            text = None
        if text:
            return text
        return ("このコースと車の組み合わせは、台帳にまだデータがない。"
                "走った後にCoachボードへ記録されると、次から重点を伝えられるよ。")

    if intent == "fuel":
        laps = engineer.fuel_laps_remaining(snap)
        if laps is None:
            return f"燃料は{snap.fuel_level_l:.1f}リットル。1周あたりの消費はまだ計測中。"
        return (f"燃料は{snap.fuel_level_l:.1f}リットル、あと{laps:.1f}周分。"
                f"1周あたり{engineer.fuel_per_lap_l:.2f}リットル消費しているよ。")

    if intent == "compound":
        if snap.tire_compound_name:
            return f"今のタイヤは{snap.tire_compound_name}コンパウンドだよ。"
        if snap.tire_compound is not None:
            return f"コンパウンド番号は{snap.tire_compound}番。名前はセッション情報から取得できていない。"
        return "この車・セッションではコンパウンド情報が取得できていない。"

    if intent == "tire":
        if not snap.tire_temp_c and not snap.tire_wear:
            return "この車ではタイヤ温度と摩耗のデータが取れていない。"
        parts = []
        hottest = max(snap.tire_temp_c.items(), key=lambda kv: kv[1], default=None)
        if hottest:
            parts.append(f"一番熱いのは{CORNER_JA.get(hottest[0], hottest[0])}で{hottest[1]:.0f}度")
        if snap.tire_wear:
            worst = min(snap.tire_wear.items(), key=lambda kv: kv[1])
            parts.append(f"一番減っているのは{CORNER_JA.get(worst[0], worst[0])}で残り{worst[1] * 100:.0f}パーセント")
        return "タイヤは、" + "。".join(parts) + "。"

    if intent == "gap_ahead":
        if snap.gap_ahead_s is None:
            return "前に車はいないか、ギャップが計測できていない。"
        return f"前とのギャップは{snap.gap_ahead_s:.1f}秒。"

    if intent == "gap_behind":
        if snap.gap_behind_s is None:
            return "後ろに車はいないか、ギャップが計測できていない。"
        return f"後ろとのギャップは{snap.gap_behind_s:.1f}秒。"

    if intent == "position":
        return f"現在{snap.position}位。" if snap.position else "順位はまだ計測できていない。"

    if intent == "lap_time":
        if snap.last_lap_time <= 0:
            return "まだ完了したラップがない。"
        msg = f"前周は{format_lap_time(snap.last_lap_time)}"
        if snap.best_lap_time > 0:
            msg += f"、ベストは{format_lap_time(snap.best_lap_time)}"
        return msg + "。"

    if intent == "laps_remain":
        if snap.laps_remain < 0 or snap.laps_remain > 1000:
            return "残り周数は周回数レースではないため不明。時間制レースを確認して。"
        return f"残り{snap.laps_remain:.0f}周。"

    if intent == "pit":
        plan = engineer.pit_plan(snap)
        if not plan["known"]:
            return "燃料消費の計測が終わるまでは、ピット要否はまだ判断できない。あと1、2周走って。"
        if not plan["needs_pit"]:
            return "ピットは不要。燃料はフィニッシュまで足りる計算だよ。"
        msg = (f"ピット推奨。あと{plan['laps_until_pit']:.1f}周以内に入って、"
               f"{plan['add_litres']:.0f}リットル給油して。")
        if plan["tire_change"]:
            msg += "タイヤ交換も推奨するよ。"
        return msg

    if intent == "ers":
        regen_binary = (snap.ers_regen_gain is not None
                        and (snap.ers_regen_gain <= 0.05 or snap.ers_regen_gain >= 0.95))
        if snap.ers_soc is None and snap.ers_mode is None and not regen_binary:
            msg = "この車・セッションでは、ERSバッテリー残量のデータがテレメトリから取得できていない。"
            if snap.manual_boost is not None:
                msg += "ブースト状態だけは分かるよ。"
            return msg
        parts = []
        if snap.ers_soc is not None:
            parts.append(f"ERSのバッテリー残量は{snap.ers_soc * 100:.0f}パーセント")
        if snap.ers_mode is not None:
            name = ERS_MODE_NAMES.get(snap.ers_mode)
            if name:
                parts.append(f"デプロイモードは{name}（{snap.ers_mode}番）")
            else:
                parts.append(f"デプロイモードは{snap.ers_mode}番")
        if snap.ers_regen_gain is not None and (snap.ers_regen_gain <= 0.05
                                                or snap.ers_regen_gain >= 0.95):
            parts.append("リチャージはオン" if snap.ers_regen_gain >= 0.5
                         else "リチャージはオフ")
        return "。".join(parts) + "。"

    if intent == "engine":
        return (f"水温は{snap.water_temp_c:.0f}度、油圧は{snap.oil_press_bar:.1f}バール。"
                + ("エンジン警告が出ているので注意して。" if snap.engine_warnings & ENGINE_FAULT_MASK else "異常はないよ。"))

    if intent == "sector":
        s = engineer.sectors.summary()
        if not s["best"]:
            return "セクターのデータはまだ揃っていない。あと1、2周走ると分析できるよ。"
        msg = (f"ベストセクターは、1が{s['best'][0]:.1f}秒、2が{s['best'][1]:.1f}秒、3が{s['best'][2]:.1f}秒。"
               f"つなげると{format_lap_time(s['theoretical_best'])}が出る計算。")
        if s["weakest"]:
            msg += f"直近の周ではセクター{s['weakest'][0]}で{s['weakest'][1]:.1f}秒落としている。"
        return msg

    if intent == "incident":
        if snap.incident_count < 0:
            return "インシデント数はこのセッションでは取得できていない。"
        if snap.incident_count == 0:
            return "インシデントはまだ0。クリーンに走れているよ。"
        return f"現在のインシデントは{snap.incident_count}ポイント。無理のない範囲でクリーンを意識して。"

    if intent == "summary":
        bits = []
        if snap.position:
            bits.append(f"{snap.position}位")
        if snap.laps_remain >= 0:
            bits.append(f"残り{snap.laps_remain:.0f}周")
        laps = engineer.fuel_laps_remaining(snap)
        if laps is not None:
            bits.append(f"燃料あと{laps:.1f}周分")
        if snap.gap_ahead_s is not None:
            bits.append(f"前と{snap.gap_ahead_s:.1f}秒")
        if snap.gap_behind_s is not None:
            bits.append(f"後ろと{snap.gap_behind_s:.1f}秒")
        return "状況は、" + "、".join(bits) + "。" if bits else "まだ状況データが揃っていない。"

    return "ごめん、その質問は分からなかった。「燃料」「タイヤ」「ギャップ」「ピット」「状況」などで聞いてみて。"
