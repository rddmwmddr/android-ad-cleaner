"""PLG110（OPPO Find X9 Pro）：未确认页面/控件时不点击，并保留服务类开关。"""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tool"))
sys.path.insert(0, str(ROOT / "tests"))
import run
import fixtures
from recipe_case import load, radios

RECIPE = ROOT / "recipes/oppo/PLG110/PLG110.toml"


class Plg110RecipeTests(unittest.TestCase):
    def setUp(self):
        self.p = Mock()
        self.p.changed = []
        self.p.locked.return_value = False
        self.scope = load(self.p, RECIPE)
        self.read_switches = Mock()
        fixtures.patch_surface(self, "read_switches",
                               lambda p, rt, *a, **k: self.read_switches(*a, **k))

    def states(self, before, after):
        self.read_switches = Mock(side_effect=[before, after])

    def close(self, names, **kwargs):
        return self.scope["close_named_expect"](names, "测试设置", "test/Settings", "测试设置", **kwargs)

    def test_model_uses_its_own_versioned_recipe(self):
        path, reference = run.recipe_for("PLG110", "OPPO")
        self.assertFalse(reference)
        self.assertEqual(Path(path), RECIPE)
        self.assertEqual(run.recipe_meta(path)["build"], "PLG110_16.0.10")
        self.assertEqual(len(run.recipe_meta(path)["steps"]), 9)

    def test_missing_target_prevents_all_switch_changes(self):
        self.read_switches = Mock(return_value={"应用安全": True})
        with self.assertRaisesRegex(RuntimeError, "未识别全部目标"):
            self.close(["个性化推荐"])
        self.p.off.assert_not_called()

    def test_already_closed_target_does_not_touch_service_switch(self):
        self.states({"个性化推荐": False, "应用安全": True},
                    {"个性化推荐": False, "应用安全": True})
        self.close(["个性化推荐"])
        self.p.off.assert_not_called()
        self.assertEqual(self.scope["VERIFIED_SWITCHES"], 1)

    def test_carousel_choices_detects_radios(self):
        root = radios(show=True)
        choices = self.scope["carousel_choices"](root)
        self.assertTrue(choices["显示轮播推荐"][0])
        self.assertFalse(choices["不显示轮播推荐"][0])

    def test_oppo_optional_actions_and_safety_guards(self):
        self.assertEqual(run.FAMILY.get("oppo"), "oppo")
        self.assertIn("com.opos.ads", run.AD_PKGS["oppo"])
        self.assertIn("com.nearme.instant.platform", run.QUICKAPP_KEEP)
        self.assertIn("com.heytap.quicksearchbox", run.NEVER)
        self.assertIn("com.coloros.assistantscreen", run.NEVER)

    def test_browser_segment_matches_package_prefixed_focus_activity(self):
        """#1591: PLG110 浏览器段在 raise 模式下应匹配带包名前缀的前台 Activity。"""
        from types import SimpleNamespace

        state = {"focus": "com.android.launcher/.Launcher", "page": ""}
        pages = {
            "浏览器": [("隐私", (100, 300), {"class": "android.widget.TextView"})],
            "隐私": [
                ("广告管理", (100, 300), {"class": "android.widget.TextView"}),
                ("个性化管理", (100, 500), {"class": "android.widget.TextView"}),
            ],
            "广告管理": [],
            "个性化管理": [],
        }
        switches_by_page = {
            "广告管理": [("开屏广告", False, (900, 300)), ("资讯列表广告", False, (900, 500))],
            "个性化管理": [("个性化搜索推荐", False, (900, 300)), ("个性化广告推荐", False, (900, 500))],
        }

        def shell(cmd, timeout=None):
            if "com.heytap.browser" in cmd:
                state["focus"] = "com.heytap.browser/com.heytap.browser.settings.component.BrowserPreferencesPage"
                state["page"] = "浏览器"
            return SimpleNamespace(output="", exit_code=0)

        phone = fixtures.fake_phone(clock=fixtures.Clock(), shell=shell)
        fixtures.stub(phone, "focus", lambda *a, **kw: state["focus"])
        fixtures.stub(phone, "locked", lambda *a, **kw: False)
        fixtures.stub(phone, "texts", lambda *a, **kw: [
            (state["page"], (50, 50), {"class": "android.widget.TextView"})
        ] + pages.get(state["page"], []))
        fixtures.stub(phone, "switches", lambda *a, **kw: switches_by_page.get(state["page"], []))

        def tap(target, *args, **kw):
            if target in pages:
                state["focus"] = "com.heytap.browser/com.heytap.browser.settings.component.BrowserPreferenceActivity"
                state["page"] = target
                return True
            return False

        def back(*args, **kw):
            if state["page"] in ("广告管理", "个性化管理"):
                state["page"] = "隐私"
                state["focus"] = "com.heytap.browser/com.heytap.browser.settings.component.BrowserPreferenceActivity"

        fixtures.stub(phone, "tap", tap)
        fixtures.stub(phone, "back", back)

        self.read_switches = Mock(side_effect=[
            {"开屏广告": False, "资讯列表广告": False},
            {"个性化搜索推荐": False, "个性化广告推荐": False},
        ])
        scope, _ = fixtures.load_recipe(phone, RECIPE, only=["浏览器"])
        self.assertEqual(scope["RESULTS"], [("浏览器", "完成")])
        self.assertEqual(scope["VERIFIED_SWITCHES"], 4)

if __name__ == "__main__":
    unittest.main()
