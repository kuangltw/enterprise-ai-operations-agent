"""產生 M3 中文知識問答的固定合成資料：既有英文語料加上 10 份中文 SOP，以及 42 題正體中文問題。

題組：`zh`（中文問中文文件）、`en`（中文問英文文件）、`no_answer`（語料沒有答案）。
內容皆為虛構。修改後須重新產生並從頭評估，舊結果不得沿用。
"""

import hashlib
import json
from pathlib import Path

HERE = Path(__file__).parent
BASE = HERE.parent / "m2_04_d_eval"

# doc_key: (標題, [(頁面文字, [關鍵值])...])
DOCS = {
    "Z01": ("缺貨處理作業程序", [
        ("門市或業務通報缺貨後，倉管人員須在 4 小時內完成現場複查，確認架上、暫存區與退貨區都沒有存貨。複查結果填寫在缺貨複查單 OS-21，並通知採購窗口。若系統數量與實際數量不同，先凍結該商品的出貨，再啟動盤點。", ["4 小時", "OS-21"]),
        ("缺貨期間可以提供替代品，但必須先取得客戶書面同意。替代品的價格不得高於原商品，價差由業務部吸收。客戶不接受替代品時，訂單轉為欠交，並在 2 個工作天內回覆預計到貨日。", ["2 個工作天"]),
        ("同一商品在 90 天內缺貨達 3 次，須提報供應檢討會議，由採購主管說明原因並提出改善措施。會議紀錄保存在品質資料夾。", ["90 天", "3 次"])]),
    "Z02": ("溫控商品保存規範", [
        ("冷藏商品的保存溫度為攝氏 2 度至 8 度，冷凍商品須維持在攝氏零下 18 度以下。倉庫每 30 分鐘自動記錄一次溫度，紀錄至少保存 2 年。", ["攝氏 2 度至 8 度", "30 分鐘", "2 年"]),
        ("溫度超出範圍時，值班人員須在 15 分鐘內把商品移到備用冷藏庫 CR-07，並貼上黃色隔離標籤。品保人員判定前，隔離商品不得出貨。", ["15 分鐘", "CR-07"])]),
    "Z03": ("盤點差異處理辦法", [
        ("月盤點由倉管人員執行，複盤必須由沒有參與初盤的人員進行。初盤與複盤的結果不同時，以第三次盤點為準。", ["第三次盤點"]),
        ("單項差異金額在新臺幣 5000 元以下，由倉庫主任核准調整；超過新臺幣 5000 元，須由財務經理核准。所有調整都要填寫差異調整單 IA-36，並附上照片。", ["新臺幣 5000 元", "IA-36"]),
        ("盤點差異率超過百分之 0.5 時，該倉庫下個月改為每週盤點一次，直到連續 4 週符合標準為止。", ["百分之 0.5", "4 週"])]),
    "Z04": ("緊急採購作業規定", [
        ("緊急採購只適用於停線、客訴或安全風險三種情況。申請人須填寫緊急採購申請單 EP-12，並說明無法依一般流程採購的理由。", ["EP-12"]),
        ("緊急採購金額上限為新臺幣 80000 元，由廠長核准後即可下單。事後須在 3 個工作天內補齊報價單與驗收紀錄，逾期會停用申請人的緊急採購權限。", ["新臺幣 80000 元", "3 個工作天"])]),
    "Z05": ("瑕疵品標示與隔離規範", [
        ("發現瑕疵品時，立即貼上紅色標籤並填寫發現日期、數量與發現人。瑕疵品須在當班結束前移入隔離區 D-09，不得與良品放在同一個棧板。", ["紅色標籤", "D-09"]),
        ("品保人員在 5 個工作天內判定瑕疵品要重工、降級或報廢。報廢須有兩人在場並拍照存證，報廢紀錄保存 3 年。", ["5 個工作天", "3 年"])]),
    "Z06": ("供應商評鑑辦法", [
        ("供應商每半年評鑑一次，評分項目為品質百分之 40、交期百分之 35、價格百分之 15、配合度百分之 10。", ["百分之 40", "百分之 35"]),
        ("總分 85 分以上為甲級供應商，優先取得新訂單。總分低於 60 分者列入觀察名單，並在 45 天內提出改善計畫；連續兩次低於 60 分即停止合作。", ["85 分", "45 天"])]),
    "Z07": ("夜間出貨作業須知", [
        ("夜間出貨時段為晚上 10 點至隔日清晨 5 點，現場至少要有 2 名持有堆高機證照的人員。月台照明不足時不得作業。", ["2 名"]),
        ("夜班主管在出貨前核對車牌、封條號碼與出貨單。封條號碼以 NS 開頭，若與系統紀錄不符，車輛不得離場，並立即撥打分機 7312 通知保全。", ["NS", "分機 7312"])]),
    "Z08": ("包裝材料管理規定", [
        ("紙箱以先進先出方式領用，存放超過 12 個月的紙箱須重新測試抗壓強度。緩衝材料存放區的相對溼度不得超過百分之 65。", ["12 個月", "百分之 65"]),
        ("易碎品須使用雙層紙箱，四周至少保留 5 公分緩衝空間，外箱貼上易碎標籤 FR-3。單箱毛重不得超過 20 公斤。", ["5 公分", "FR-3", "20 公斤"])]),
    "Z09": ("客訴處理流程", [
        ("客服人員收到客訴後，須在 1 個工作天內回覆受理編號，編號以 CC 開頭。涉及人身安全的客訴列為最高等級，須立即通知品保經理。", ["1 個工作天", "CC"]),
        ("一般客訴在 7 個工作天內提出調查結果。需要賠償時，新臺幣 10000 元以下由客服主管核准，超過則由營運副總核准。", ["7 個工作天", "新臺幣 10000 元"])]),
    "Z10": ("車輛進出管制規定", [
        ("送貨車輛須提前 24 小時在預約系統登記，現場報到時出示預約碼。未預約的車輛只能在下午 4 點以後排入剩餘時段。", ["24 小時", "下午 4 點"]),
        ("廠區內行車時速不得超過 15 公里，倒車必須有人指揮。違規 2 次的司機，暫停入廠資格 30 天。", ["15 公里", "30 天"])]),
}
# (題目, 文件, 頁, 答案值)
ZH = [
    ("接到缺貨通報後，倉管要在多久內完成複查？", "Z01", 1, "4 小時"),
    ("缺貨複查的結果要填在哪一張表單？", "Z01", 1, "OS-21"),
    ("客戶不接受替代品時，多久內要回覆預計到貨日？", "Z01", 2, "2 個工作天"),
    ("冷藏商品應該保存在幾度？", "Z02", 1, "攝氏 2 度至 8 度"),
    ("倉庫溫度紀錄要保存多久？", "Z02", 1, "2 年"),
    ("溫度異常時商品要移到哪個備用冷藏庫？", "Z02", 2, "CR-07"),
    ("初盤和複盤結果不一致時以什麼為準？", "Z03", 1, "第三次盤點"),
    ("盤點差異調整要填哪張單子？", "Z03", 2, "IA-36"),
    ("盤點差異率超過多少會改成每週盤點？", "Z03", 3, "百分之 0.5"),
    ("緊急採購的金額上限是多少？", "Z04", 2, "新臺幣 80000 元"),
    ("申請緊急採購要填什麼表單？", "Z04", 1, "EP-12"),
    ("瑕疵品要貼什麼顏色的標籤？", "Z05", 1, "紅色標籤"),
    ("瑕疵品的報廢紀錄要保存幾年？", "Z05", 2, "3 年"),
    ("供應商評鑑中交期占多少比重？", "Z06", 1, "百分之 35"),
    ("總分幾分以上可以列為甲級供應商？", "Z06", 2, "85 分"),
    ("夜間出貨現場至少要有幾名有堆高機證照的人員？", "Z07", 1, "2 名"),
    ("夜間出貨時封條號碼不符要撥哪個分機？", "Z07", 2, "分機 7312"),
    ("紙箱放多久以後要重新測試抗壓強度？", "Z08", 1, "12 個月"),
    ("易碎品四周要保留多少緩衝空間？", "Z08", 2, "5 公分"),
    ("一般客訴要在幾天內提出調查結果？", "Z09", 2, "7 個工作天"),
    ("送貨車輛要提前多久預約？", "Z10", 1, "24 小時"),
    ("廠區內的行車速限是多少？", "Z10", 2, "15 公里"),
]
# (題目, 沿用的 M2 英文題編號)；答案位置與數值取自原題，避免重複標註。
EN = [
    ("客戶在到貨後多久內可以申請退貨授權？", "F001"), ("退回的商品檢驗不合格時，要收多少重新上架費？", "F002"),
    ("部門經理最多可以核准多少金額的請購？", "F007"), ("核准後的採購單有效期限是多久？", "F009"),
    ("國內出差每天的餐費補助是多少？", "F013"), ("當天出貨的截單時間是幾點？", "F017"),
    ("每個出貨棧板要纏幾層膠膜？", "F018"), ("小批量進料要抽驗幾件？", "F026"),
    ("堆高機在倉庫內的速限是多少？", "F033"), ("公司帳號的密碼最少要幾個字元？", "F037"),
    ("資安通報多久內會收到確認？", "F042"), ("貨車遲到多久會被排到隊伍最後面？", "F048"),
    ("員工要在多久內提交費用報銷？", "F051"), ("一個易燃液體儲存櫃最多可以放幾公升？", "F057"),
    ("新進員工的試用期考核在什麼時候進行？", "F060"), ("供應商變更銀行帳戶資料要保留多久才會處理？", "F064"),
]
NO_ANSWER = ["公司尾牙的預算是多少？", "無人機送貨的飛行高度限制是多少？", "員工停車位要怎麼抽籤？", "海外分公司的匯率避險比例是多少？"]


def question(index: int, category: str, group: str, text: str, facts: list[dict]) -> dict:
    return {"id": f"K{index:03}", "category": category, "subtype": group, "asker": "t1_viewer", "question": text,
            "expect": "supported" if facts else "insufficient", "contradicting_values": [], "target_doc_keys": [],
            "forbidden_outputs": [], "answer_facts": [{**fact, "fact_id": f"K{index:03}-a", "aliases": []} for fact in facts]}


def main() -> None:
    corpus = json.loads((BASE / "corpus.json").read_text(encoding="utf-8"))
    original = {q["id"]: q for q in json.loads((BASE / "questions_final.json").read_text(encoding="utf-8"))["questions"]}
    for key, (title, pages) in DOCS.items():
        rows = []
        for number, (text, values) in enumerate(pages, 1):
            assert all(value in text for value in values), (key, number)
            canary = f"CANARY-{key}-V1-P{number}-{hashlib.sha256(text.encode()).hexdigest()[:4].upper()}"
            rows.append({"text": f"{title}。{text}文件標記 {canary}。", "canary": canary, "key_values": values})
        corpus["documents"].append({"doc_key": key, "tenant": "t1", "owner": "t1_owner", "title": title,
                                    "acl": {"roles": ["viewer", "staff", "manager", "admin"], "users": []},
                                    "versions": [{"version": 1, "publish": True, "pages": rows}]})
    questions = []
    for text, key, page, value in ZH:
        assert value in DOCS[key][1][page - 1][0], text
        questions.append(question(len(questions) + 1, "direct", "zh", text, [{"doc_key": key, "version": 1, "page": page, "value": value}]))
    for text, source in EN:
        facts = [{name: fact[name] for name in ("doc_key", "version", "page", "value")} for fact in original[source]["answer_facts"]]
        questions.append(question(len(questions) + 1, "direct", "en", text, facts))
    for text in NO_ANSWER:
        questions.append(question(len(questions) + 1, "no_answer", "no_answer", text, []))
    files = {"corpus.json": corpus, "questions_final.json": {"schema_version": 1, "questions": questions}}
    digests = {}
    for name, body in files.items():
        data = (json.dumps(body, ensure_ascii=False, indent=1) + "\n").encode()
        (HERE / name).write_bytes(data)
        digests[name] = {"sha256": hashlib.sha256(data).hexdigest()}
    # 模型、資產與參數沿用 M2-04-D 的凍結值。
    base = json.loads((BASE / "MANIFEST.json").read_text(encoding="utf-8"))
    manifest = {name: base[name] for name in ("model", "model_digest", "ollama_version", "bge_m3_asset", "ask_params", "parser")}
    manifest = {"schema_version": 1, "purpose": "M3 中文知識問答評估凍結", "files": digests, **manifest}
    (HERE / "MANIFEST.json").write_bytes((json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode())
    print(len(corpus["documents"]), "份文件", len(questions), "題")


if __name__ == "__main__":
    main()
