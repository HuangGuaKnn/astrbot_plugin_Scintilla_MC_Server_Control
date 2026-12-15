"""共享旧版展示表的服务器应按真实小版本过滤物品。"""
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from _paths import add_sys_paths

add_sys_paths()
from astrbot_plugin_Scintilla_MC_Server_Control.core.item_dictionary import ItemDictionary
from astrbot_plugin_Scintilla_MC_Server_Control.core.legacy_items import plan_give


class RegistryChecks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.jar = self.root / "server.jar"
        with zipfile.ZipFile(self.jar, "w") as z:
            z.writestr("assets/minecraft/lang/en_us.lang", "item.diamond.name=Diamond\nitem.elytra.name=Elytra\n")
        self.dic = ItemDictionary(str(self.root))

    def test_search_and_plan(self):
        names = ("diamond", "elytra", "shield", "chorus_fruit", "observer", "totem_of_undying")
        # 同对象先构建较新词典，再切换到旧服，确认搜索和发放都丢掉过期记录。
        for mc, count, allowed in (((1, 12, 2), 411, 6), ((1, 8, 9), 337, 1), ((1, 9, 4), 365, 4)):
            self.dic.mc_hint = mc
            self.dic.build()
            for i, name in enumerate(names):
                with self.subTest(mc=mc, name=name):
                    rid = "minecraft:" + name
                    ids = {row["id"] for row in self.dic.search_items(name)}
                    self.assertEqual(rid in ids, i < allowed, "I1 搜索结果须属于实际版本")
                    for label in (name, rid):
                        self.assertEqual(plan_give(self.dic, "Alex", label).ok, i < allowed)
            self.assertEqual(len(self.dic.legacy_item_registry), count)
            self.assertLessEqual({key.split(":")[1] for key in self.dic.items},
                                 self.dic.legacy_item_registry.keys())
            self.assertTrue(plan_give(self.dic, "Alex", "wool", damage=14).ok)
            self.assertTrue(plan_give(self.dic, "Alex", "snowball", 16).ok)
            self.assertFalse(plan_give(self.dic, "Alex", "snowball", 17).ok)

    def test_missing_or_wrong_snapshot(self):
        self.jar.rename(self.root / "minecraft_server.1.8.9.jar")
        self.dic.mc_hint = (1, 12, 2)
        self.dic.build()
        self.assertIn("items_1.8.9.json", self.dic.legacy_registry_diag)
        with patch.object(ItemDictionary, "_legacy_registry_dir", return_value=self.root):
            for data in (None, '[]', '{"mc":"1.12.2","items":{"elytra":{"max":1}}}'):
                if data:
                    (self.root / "items_1.8.9.json").write_text(data, encoding="utf-8")
                self.dic.build()
                self.assertFalse(self.dic.items, "I2 不得用共享展示表兜底缺失或错版的快照")
                self.assertFalse(self.dic.legacy_generation)
                self.assertFalse(plan_give(self.dic, "Alex", "elytra").ok)
                self.assertIn("1.8.9", self.dic.legacy_diag)


if __name__ == "__main__":
    unittest.main(verbosity=2)
