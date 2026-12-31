"""python -m unittest discover tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from services.ai_parser_service import AIParserService
from services.invoice_item_service import classify_item, format_items, parse_qr, parse_text, to_amount


class ItemTests(unittest.TestCase):
    def test_name_row_then_number_row(self):
        text = ("金星會員 12345678901\n美國特選嫩肩牛排\n92223\t1x\t1,420\t1,420\n"
                "KS抽取式衛生紙\n109999\t2x\t369\t738 T\n商品數小計\t2\n總金額（T）\t2.158\n找零\t0")
        result = AIParserService.parse(text)
        self.assertEqual([(i["品名"], i["數量"], i["金額"], i["細分類"]) for i in result["明細"]],
                         [("美國特選嫩肩牛排", 1, 1420, "菜錢"), ("KS抽取式衛生紙", 2, 738, "衛生紙")])
        self.assertEqual(result["推算總金額"], "2158")
        self.assertEqual(result["明細檢核"], "相符")
        self.assertEqual([(g["category"], g["amount"]) for g in result["分類"]],
                         [("飲食", 1420), ("生活物品", 738)])

    def test_missing_item_is_flagged(self):
        result = AIParserService.parse("鮮奶\n12345\t1x\t90\t90\n總計\t190")
        self.assertTrue(result["明細檢核"].startswith("不符"))

    def test_inline_rows(self):
        items = parse_text("野川蛋黃派10粒\t10\t65TX\n可口可樂1250CC\t2Q\t76TX\n拿鐵 2 x 50 100\n總計\t103")
        self.assertEqual([(i["品名"], i["數量"], i["單價"], i["金額"]) for i in items],
                         [("野川蛋黃派10粒", 1, 65, 65), ("可口可樂1250CC", 2, 38, 76), ("拿鐵", 2, 50, 100)])

    def test_fuel(self):
        items = parse_text("油品：95無铅汽油\n原單價:28.2元 數量:45.51公升\n金額：1283元（TX）")
        self.assertEqual((items[0]["品名"], items[0]["金額"], items[0]["細分類"]), ("95無鉛汽油", 1283, "油錢"))

    def test_numbers_that_are_not_items(self):
        self.assertEqual(parse_text("卡號\n2026/01/06\t13:58\n000136\t123456789012\t149\n新增\t扣點\t累計\n1\t0\t228"), [])

    def test_qr(self):
        items = parse_qr(":**********:2:2:1:紅茶:2:25:便當:1:90:")
        self.assertEqual([(i["品名"], i["金額"], i["細分類"]) for i in items], [("紅茶", 50, "飲料"), ("便當", 90, "餐廳")])
        self.assertEqual(parse_qr(None), [])

    def test_classify_uses_head_noun(self):
        for name, sub in {"迷你葡萄乾鬆餅": "零食", "牛奶巧克力": "零食", "茼蒿菜": "菜錢", "咖啡杯": "雜貨",
                          "Beef Steak": "菜錢", "Green Tea": "飲料", "XYZ": None}.items():
            self.assertEqual(classify_item(name)[1], sub, name)

    def test_amount_and_format(self):
        self.assertEqual([to_amount(v) for v in ("1,420", "3.346", "28.7", "99")], [1420, 3346, 28.7, 99])
        self.assertEqual(format_items(parse_qr(":*:1:1:1:紅茶:2:25")), "紅茶 | 2 | 25 | 50 | 飲食 | 飲料")


if __name__ == "__main__":
    unittest.main()
