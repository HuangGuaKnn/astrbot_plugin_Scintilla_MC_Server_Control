"""三态主题、显示偏好的 API 与偏好文件往返。"""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from _paths import add_sys_paths, require_app

require_app()
add_sys_paths()

from astrbot_plugin_Scintilla_MC_Server_Control.core import web_api


class ThemeChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "theme.json"
        self.api = web_api.McControlWebApi(None)
        paths = patch.multiple(self.api, _ui_pref_path=lambda: self.path, _legacy_ui_pref_path=lambda: None)
        paths.start()
        self.addCleanup(paths.stop)

    async def save(self, value):
        with patch.object(self.api, "_body", AsyncMock(return_value=({"theme": value}, None))):
            return json.loads((await self.api.save_ui_theme()).body)

    async def read(self):
        return json.loads((await self.api.get_ui_theme()).body)

    async def save_display(self, changes):
        with patch.object(self.api, "_body", AsyncMock(return_value=(changes, None))):
            return json.loads((await self.api.save_ui_display()).body)

    async def read_display(self):
        return json.loads((await self.api.get_ui_display()).body)

    async def test_display_round_trip(self):
        await self.save("dark")
        await self.save("follow")
        initial_theme = self.path.read_bytes()
        self.assertEqual(await self.read_display(), {"ok": True, "display": None})
        self.assertFalse(self.api._display_path().exists())
        expected = {"inset": 24, "plain": False, "sceneBlur": 0, "cardBlur": 18}
        self.assertEqual(await self.save_display({"inset": 24}), {"ok": True, "display": expected})
        for change in ({"sceneBlur": 24, "cardBlur": 0}, {"plain": True}, {"inset": None}):
            expected.update(change)
            if await self.save_display(change) != {"ok": True, "display": expected}:
                raise AssertionError("D21 单项调整须保留另一窗口写入的其他偏好")
        self.assertEqual(initial_theme, self.path.read_bytes())
        await self.save("light")
        other = web_api.McControlWebApi(None)
        with patch.object(other, "_ui_pref_path", return_value=self.path):
            restored = json.loads((await other.get_ui_display()).body)
        self.assertEqual(restored, {"ok": True, "display": expected})

    async def test_display_invalid_or_failed_write(self):
        await self.save_display({"cardBlur": 36, "inset": 0})
        path = self.api._display_path()
        original = path.read_bytes()
        for changes in ({}, {"theme": "dark"}, {"plain": 1}, {"sceneBlur": -1}, {"cardBlur": True},
                        {"cardBlur": 37}, {"sceneBlur": 25}, {"inset": 25}, {"inset": "2"},
                        {"cardBlur": None}, {"inset": 1.5}, {"sceneBlur": 5, "other": 42}):
            if (await self.save_display(changes))["ok"] or path.read_bytes() != original:
                raise AssertionError("D22 非法显示偏好须整笔拒绝并保留原件")
        with patch.object(Path, "replace", side_effect=PermissionError):
            self.assertFalse((await self.save_display({"sceneBlur": 1}))["ok"])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(path.parent.iterdir()), [path])
        for damaged in (b"{broken", b'{"plain": 0}'):
            path.write_bytes(damaged)
            self.assertFalse((await self.read_display())["ok"])
            self.assertFalse((await self.save_display({"sceneBlur": 1}))["ok"])
            self.assertEqual(path.read_bytes(), damaged)

    async def test_theme_modes_and_legacy_clear(self):
        self.assertEqual(await self.read(), {"ok": True, "theme": None})
        for value in ("light", "dark", "follow"):
            expected = {"ok": True, "theme": value}
            if await self.save(value) != expected or await self.read() != expected:
                raise AssertionError("T1 三种主题必须原样保存并恢复")
        self.assertEqual(json.loads(self.path.read_bytes()), {"theme": "follow", "manual_theme": "dark"})
        self.assertEqual(await self.save("light"), {"ok": True, "theme": "light"})
        self.assertEqual(json.loads(self.path.read_bytes()), {"theme": "light"})
        self.assertEqual(await self.save(None), {"ok": True, "theme": None})
        self.assertEqual(await self.read(), {"ok": True, "theme": None})

    async def test_invalid_theme_uses_light_and_warns(self):
        with patch.object(web_api.logger, "warning") as warning:
            for value in ("invalid", 0, [], True):
                if await self.save(value) != {"ok": True, "theme": "light"}:
                    raise AssertionError("T1 非法主题必须回落浅色")
            self.path.write_text('{"theme":"unknown"}', encoding="utf-8")
            self.assertEqual(await self.read(), {"ok": True, "theme": "light"})
        if warning.call_count != 5:
            raise AssertionError("T1 非法主题必须记录告警")


if __name__ == "__main__":
    unittest.main(verbosity=2)
