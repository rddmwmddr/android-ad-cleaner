"""守护复查审计模式的锚点（ADR-0027、#823）：只读回读机型脚本并产出四档结局。

钉住四件事：
1. `Toggler.off()` 在 `audit_session` 下与默认路径共用 `plan_switches()` 与翻页，一下开关都不点，
   产出 `reverted / missing / greyed / unconfirmed` 四档结局与 `guard_audit` 事件，跨屏互斥且带外行不漏；
2. 锁屏与滑离当前设置页在记入 `unconfirmed` 后继续上抛，安全模式整页全关无期望清单时报未确认、有期望清单时按清单复查；
3. 解释器（`close_all` / `close_listed` / `code`）、家族库自定义拨动与门面 `tap("全部关闭")` 在审计模式下全部只读；
4. `fast.py audit` 与 `run` 共用预检，按 `unconfirmed` 决定退出码 0/1（锁屏为 2），并严格核对 `--expect` 清单。
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tool"))
sys.path.insert(0, str(ROOT / "tests"))

import adb_link  # noqa: E402
import events  # noqa: E402
import fast  # noqa: E402
import recipe_runtime  # noqa: E402
from catalog import interpreter  # noqa: E402
from fixtures import Clock, fake_phone, install_clock, phone_stub  # noqa: E402


def switch_node(title, checked, y, *, enabled=True, cls="android.widget.Switch"):
    en = "true" if enabled else "false"
    ck = "true" if checked else "false"
    return (
        f'<node class="android.widget.LinearLayout" bounds="[0,{y - 40}][1080,{y + 40}]">'
        f'<node class="android.widget.TextView" text="{title}" bounds="[48,{y - 30}][700,{y + 30}]"/>'
        f'<node class="{cls}" checkable="true" clickable="true" enabled="{en}" checked="{ck}" '
        f'bounds="[900,{y - 25}][1020,{y + 25}]"/>'
        f"</node>"
    )


def xml_page(*nodes, pkg="com.android.settings"):
    return (
        f'<hierarchy rotation="0"><node package="{pkg}" scrollable="true" bounds="[0,0][1080,2340]">'
        + "".join(nodes)
        + "</node></hierarchy>"
    )


def capture_events(fn, *, on=True):
    out = io.StringIO()
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("AAC_EVENTS", None)
        if on:
            os.environ["AAC_EVENTS"] = "1"
        with contextlib.redirect_stdout(out):
            result = fn()
    lines = out.getvalue().splitlines()
    human = "\n".join(line for line in lines if not events.is_event(line))
    sent = [events.parse_data(line) for line in lines if events.is_event(line)]
    return human, sent, result


class AuditSessionAndFourOutcomesTests(unittest.TestCase):
    def test_audit_session_restores_flags_even_on_exception(self):
        self.assertFalse(fast._toggler.AUDIT_MODE)
        self.assertIsNone(fast._toggler.AUDIT_EXPECT)
        self.assertFalse(fast._toggler.AUDIT_RECIPE_SCOPE)
        with self.assertRaises(ValueError):
            with fast.audit_session(expect=["个性化广告"], recipe_scope=True):
                self.assertTrue(fast._toggler.AUDIT_MODE)
                self.assertEqual(fast._toggler.AUDIT_EXPECT, ["个性化广告"])
                self.assertTrue(fast._toggler.AUDIT_RECIPE_SCOPE)
                raise ValueError("boom")
        self.assertFalse(fast._toggler.AUDIT_MODE)
        self.assertIsNone(fast._toggler.AUDIT_EXPECT)
        self.assertFalse(fast._toggler.AUDIT_RECIPE_SCOPE)

    def test_single_page_four_outcomes_and_zero_clicks(self):
        tree = xml_page(
            switch_node("个性化推荐", True, 400),
            switch_node("限制广告跟踪", False, 600),
            switch_node("摇一摇广告", True, 800, enabled=False),
            switch_node("应用更新", True, 1000),
        )
        p = fake_phone(size=(1080, 2340), stages=[(0.0, tree)])
        p.screen.scroll_top = lambda: None
        p.screen.scroll_more = lambda: False
        clicks = []
        p.screen.click = lambda x, y: clicks.append((x, y))

        def call(on):
            p.toggler.audit = fast.AuditLedger()
            with fast.audit_session():
                return p.off(
                    only=["个性化推荐", "限制广告跟踪", "摇一摇广告", "消失的开关"],
                    keep=["应用更新"],
                    page="隐私设置",
                )

        human_on, sent, page_res = capture_events(lambda: call(True), on=True)
        human_off, sent_off, _ = capture_events(lambda: call(False), on=False)
        self.assertEqual(clicks, [])
        self.assertEqual(p.changed, [])
        self.assertEqual(p.missed, [])
        self.assertEqual(page_res.reverted, ("个性化推荐", "限制广告跟踪"))
        self.assertEqual(page_res.missing, ("消失的开关",))
        self.assertEqual(page_res.greyed, ("摇一摇广告",))
        self.assertEqual(page_res.unconfirmed, ())
        self.assertEqual(human_on, human_off)
        self.assertEqual(sent_off, [])
        self.assertEqual(len(sent), 1)
        self.assertEqual(
            sent[0],
            {
                "kind": "guard_audit",
                "page": "隐私设置",
                "pages": 1,
                "reverted": ["个性化推荐", "限制广告跟踪"],
                "missing": ["消失的开关"],
                "greyed": ["摇一摇广告"],
                "unconfirmed": [],
            },
        )

    def test_out_of_band_switch_is_classified_not_dropped(self):
        # y=60 落在 0.08*2340=187.2 之上：执行期不点，只读复查仍须记入被改回（#823）。
        tree = xml_page(switch_node("顶部个性化广告", True, 60))
        p = fake_phone(size=(1080, 2340), stages=[(0.0, tree)])
        p.screen.scroll_top = lambda: None
        p.screen.scroll_more = lambda: False
        with fast.audit_session():
            res = p.off(only=["顶部个性化广告"], page="顶栏页")
        self.assertEqual(res.reverted, ("顶部个性化广告",))

    def test_multi_screen_reverted_and_greyed_stay_mutually_exclusive(self):
        screen1 = xml_page(
            switch_node("跨屏开关甲", True, 400, enabled=False),
            switch_node("跨屏开关乙", True, 600, enabled=True),
        )
        screen2 = xml_page(
            switch_node("跨屏开关甲", True, 400, enabled=True),
            switch_node("跨屏开关乙", True, 600, enabled=False),
        )
        pages = [screen1, screen1, screen1, screen2, screen2]
        p = fake_phone(size=(1080, 2340), stages=[(0.0, screen1)])
        p.screen.tree = lambda: fast.ET.fromstring(pages.pop(0) if pages else screen2)
        p.screen.scroll_top = lambda: None
        scrolled = [True, False]
        p.screen.scroll_more = lambda: scrolled.pop(0)
        with fast.audit_session():
            res = p.off(page="双屏页")
        self.assertEqual(res.pages, 2)
        self.assertEqual(res.reverted, ("跨屏开关乙", "跨屏开关甲"))
        self.assertEqual(res.greyed, ())

    def test_keep_excluded_row_does_not_mask_missing_expectation(self):
        tree = xml_page(switch_node("应用安全推荐", False, 500))
        p = fake_phone(size=(1080, 2340), stages=[(0.0, tree)])
        p.screen.scroll_top = lambda: None
        p.screen.scroll_more = lambda: False
        with fast.audit_session(expect={"商店": ["应用安全推荐"]}):
            res = p.off(keep=["应用安全推荐"], page="商店")
        self.assertEqual(res.missing, ("应用安全推荐",))

    def test_toggler_confirm_is_noop_in_audit_mode(self):
        p = phone_stub(W=1080, H=2340)
        p.screen.confirm_target = Mock(return_value=("确定", (500, 1200)))
        p.screen.click = Mock()
        with fast.audit_session():
            self.assertIsNone(p.confirm())
        p.screen.click.assert_not_called()


class AuditSafetyAndPropagationTests(unittest.TestCase):
    def test_mid_page_lockscreen_records_unconfirmed_and_halts_remaining_steps(self):
        p = fake_phone(size=(1080, 2340), stages=[(0.0, xml_page(switch_node("个性化广告", False, 500)))])
        p.screen.scroll_top = lambda: None
        locked_reads = [False, True]
        p.conn.locked = lambda: locked_reads.pop(0) if locked_reads else True
        rt = recipe_runtime.Runtime(p)

        @rt.step("第一段")
        def step1():
            p.off(only=["个性化广告"], page="第一段·子页")

        @rt.step("第二段")
        def step2():
            p.off(only=["热搜榜"], page="第二段·子页")

        with fast.audit_session():
            rt.run()
        p.toggler.audit.reconcile(audit_notes=rt.audit_notes)
        self.assertTrue(rt.halted)
        self.assertEqual(
            p.toggler.audit.unconfirmed,
            [("第一段·子页", "手机锁屏，请机主解锁"), ("第二段", "前一段中止了整批")],
        )

    def test_leave_page_during_scroll_records_unconfirmed_and_aborts_segment(self):
        p = fake_phone(size=(1080, 2340), stages=[(0.0, xml_page(switch_node("个性化广告", False, 500)))])
        p.screen.scroll_top = lambda: None

        def leave():
            raise RuntimeError("滑动后离开了当前设置页（com.other/.Main），停止本段")

        p.screen.scroll_more = leave
        after_called = []
        rt = recipe_runtime.Runtime(p)

        @rt.step("负一屏")
        def step_neg():
            p.off(only=["个性化广告"], page="负一屏·设置")
            after_called.append(True)

        with fast.audit_session():
            rt.run()
        p.toggler.audit.reconcile(audit_notes=rt.audit_notes)
        self.assertEqual(after_called, [])
        self.assertEqual(
            p.toggler.audit.unconfirmed,
            [("负一屏·设置", "滑动后离开了当前设置页（com.other/.Main），停止本段")],
        )

    def test_safe_mode_page_wide_without_expect_is_unconfirmed_but_with_expect_checks_items(self):
        tree = xml_page(switch_node("个性化广告", True, 500))
        p = fake_phone(size=(1080, 2340), stages=[(0.0, tree)])
        p.screen.scroll_top = lambda: None
        p.screen.scroll_more = lambda: False
        p.safe_mode = True
        with fast.audit_session():
            unconf = p.off(page="广告跟踪")
        self.assertEqual(unconf.unconfirmed, ("安全模式不做整页复查",))
        self.assertEqual(unconf.reverted, ())

        p2 = fake_phone(size=(1080, 2340), stages=[(0.0, tree)])
        p2.screen.scroll_top = lambda: None
        p2.screen.scroll_more = lambda: False
        p2.safe_mode = True
        with fast.audit_session(expect={"广告跟踪": ["个性化广告"]}):
            checked = p2.off(page="广告跟踪")
        self.assertEqual(checked.unconfirmed, ())
        self.assertEqual(checked.reverted, ("个性化广告",))


class InterpreterAndLibraryAuditTests(unittest.TestCase):
    def make_phone(self, tree):
        p = fake_phone(size=(1080, 2340), stages=[(0.0, tree)])
        p.screen.scroll_top = lambda: None
        p.screen.scroll_more = lambda: False
        p.screen.captures.step = "测试段"
        return p

    def test_close_all_and_close_listed_and_code_ops_in_both_modes(self):
        tree = xml_page(switch_node("热搜榜单", True, 500), switch_node("选择停用广告个性化功能", False, 700))
        p = self.make_phone(tree)
        rt = recipe_runtime.Runtime(p)
        clicks = []
        p.screen.click = lambda x, y: clicks.append((x, y))
        forbid = Mock(side_effect=AssertionError("审计模式不该执行原 code 函数"))

        with fast.audit_session():
            interpreter._close_all({"kind": "close_all", "page": "广告跟踪"}, p, rt, {})
            interpreter._close_listed(
                {"kind": "close_listed", "names": ["不存在推广位"], "page": "服务管理", "miss_print": "空"},
                p,
                rt,
                {},
            )
            p.screen.captures.step = "荣耀跟踪"
            interpreter._code({"kind": "code", "name": "assert_none_left"}, p, rt, {"assert_none_left": forbid})
            p.screen.captures.step = "三星广告"
            interpreter._code(
                {"kind": "code", "name": "protect", "args": ["停用广告个性化"]},
                p,
                rt,
                {"protect": forbid},
            )
            custom = Mock()
            interpreter._code({"kind": "code", "name": "open_app", "args": ["pkg"]}, p, rt, {"open_app": custom})

        self.assertEqual(clicks, [])
        forbid.assert_not_called()
        custom.assert_called_once_with(p, rt, "pkg")
        self.assertEqual(
            p.toggler.audit.reverted,
            [
                ("广告跟踪", "热搜榜单"),
                ("广告跟踪", "选择停用广告个性化功能"),
                ("服务管理", "选择停用广告个性化功能"),
                ("荣耀跟踪", "热搜榜单"),
                ("荣耀跟踪", "选择停用广告个性化功能"),
                ("三星广告", "选择停用广告个性化功能"),
            ],
        )
        self.assertEqual(p.toggler.audit.missing, [("服务管理", "不存在推广位")])

        # 默认模式仍走原有分支
        called_code = Mock()
        interpreter._code({"kind": "code", "name": "protect", "args": ["甲"]}, p, rt, {"protect": called_code})
        called_code.assert_called_once_with(p, rt, "甲")

    def test_phone_tap_intercepts_close_all_button_only_in_audit_mode(self):
        p_with_rows = self.make_phone(xml_page(switch_node("个性化广告", True, 500)))
        p_with_rows.navigator.tap = Mock(return_value=True)
        with fast.audit_session():
            self.assertFalse(p_with_rows.tap("全部关闭", exact=True, scrolls=0))
            self.assertTrue(p_with_rows.tap("设置", exact=True, scrolls=0))
        p_with_rows.navigator.tap.assert_called_once_with("设置", True, 0, 0.6, False, None)
        self.assertEqual(p_with_rows.toggler.audit.reverted, [("测试段", "个性化广告")])

        p_popup = self.make_phone(xml_page())
        p_popup.navigator.tap = Mock(return_value=True)
        with fast.audit_session():
            self.assertFalse(p_popup.tap("全部关闭", exact=True, scrolls=0))
        p_popup.navigator.tap.assert_not_called()
        self.assertEqual(p_popup.toggler.audit.pages, [])

        # 默认模式下「全部关闭」照常转给导航器
        self.assertTrue(p_popup.tap("全部关闭", exact=True, scrolls=0))
        p_popup.navigator.tap.assert_called_once()

    def test_runtime_confirm_require_and_audit_helpers(self):
        p = self.make_phone(xml_page(switch_node("精准项", True, 500)))
        rt = recipe_runtime.Runtime(p)
        self.assertNotIn("switches", vars(p.screen))

        with fast.audit_session():
            rt.confirm(4)
            self.assertEqual(rt.verified, 0)
            rt.require(False, "商店：回读未确认关闭")
            with self.assertRaisesRegex(RuntimeError, "未找到入口"):
                rt.require(False, "未找到入口")
            rt.require_switches({}, ["缺失项"], "商店")
            rt.audit_switch("商店", "已关项")
            rt.audit_switch("商店", "行外开关", reverted=True)
            rt.audit_switch("商店", "缺失行外", missing=True)
            rt.audit_switch("商店", "灰置行外", greyed=True)
            res_default = rt.audit_off(only=["精准项"], page="默认读法", max_screens=1)
            res_custom = rt.audit_off(
                only=["自绘项"],
                page="自定义读法",
                max_screens=1,
                switches=lambda root, _raw: [("自绘项", root is not None, (500, 500))],
            )
            self.assertNotIn("switches", vars(p.screen))
            pinned = lambda root=None: [("外层覆盖", False, (500, 500))]  # noqa: E731
            p.screen.switches = pinned
            rt.audit_off(
                only=["自绘项"],
                page="嵌套覆盖",
                max_screens=1,
                switches=lambda root, _raw: [("自绘项", False, (500, 500))],
            )
            self.assertIs(p.screen.switches, pinned)
            del p.screen.switches

        self.assertEqual(res_default.reverted, ("精准项",))
        self.assertEqual(res_custom.reverted, ("自绘项",))
        self.assertEqual(
            p.toggler.audit.reverted,
            [("商店", "行外开关"), ("默认读法", "精准项"), ("自定义读法", "自绘项")],
        )
        self.assertEqual(p.toggler.audit.missing, [("商店", "缺失行外")])
        self.assertEqual(p.toggler.audit.greyed, [("商店", "灰置行外")])

        rt.confirm(3)
        self.assertEqual(rt.verified, 3)
        with self.assertRaisesRegex(RuntimeError, "回读未确认关闭"):
            rt.require(False, "商店：回读未确认关闭")
        with self.assertRaisesRegex(RuntimeError, "未识别全部目标开关"):
            rt.require_switches({}, ["缺失项"], "商店")

    def test_recipe_lib_helpers_audit_without_clicking(self):
        tree = xml_page(switch_node("个性化推荐", True, 500), switch_node("应用建议小卡", False, 700))
        p = self.make_phone(tree)
        clicks = []
        p.screen.click = lambda x, y: clicks.append((x, y))
        p.screen.shell = lambda cmd, timeout=None: SimpleNamespace(exit_code=0, output="")
        rt = recipe_runtime.Runtime(p)
        rt.constants = {"CLOSE_NAMED_STYLE": "basic"}

        with fast.audit_session():
            interpreter.LIBRARY["close_named"](p, rt, ["个性化推荐", "缺失推荐"], "商店")
            interpreter.LIBRARY["close_with_plain_tap"](p, rt, ["个性化推荐"], "下载")
            self.assertTrue(interpreter.LIBRARY["close_titles"](p, rt, ["应用建议"]))

        self.assertEqual(clicks, [])
        self.assertIn(("商店", "个性化推荐"), p.toggler.audit.reverted)
        self.assertIn(("商店", "缺失推荐"), p.toggler.audit.missing)
        self.assertIn(("下载", "个性化推荐"), p.toggler.audit.reverted)
        self.assertIn(("", "应用建议"), p.toggler.audit.missing)


class CliAuditOrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.recipe = self.dir / "sample.toml"
        self.recipe.write_text(
            'model = "TEST"\nmodels = ["TEST"]\nbuild = "17.0.0"\n\n'
            '[[segment]]\nname = "第一段"\nops = [\n'
            '  {kind = "off", only = ["个性化推荐", "热搜榜", "摇一摇广告"], page = "第一页"},\n'
            ']\n\n'
            '[[segment]]\nname = "第二段"\nops = [\n'
            '  {kind = "off", only = ["开屏广告"], page = "第二页"},\n'
            ']\n',
            encoding="utf-8",
        )

    def make_phone(self, tree, *, build="17.0.0.1", osv=""):
        p = fake_phone(size=(1080, 2340), stages=[(0.0, tree)])
        p.screen.captures = fast.Captures("")
        p.screen.scroll_top = lambda: None
        p.screen.scroll_more = lambda: False
        answers = {
            "getprop ro.build.display.id": build,
            "getprop ro.mi.os.version.incremental": osv,
        }
        p.screen.shell = lambda command, timeout=None: answers.get(command, "")
        clock = Clock(click_cost=0.0)
        clock.t = 5.0
        install_clock(fast, clock)
        return p

    def invoke_execute(self, p, rest, *, events_on=True):
        out = io.StringIO()
        code = 0
        frozen = SimpleNamespace(time=lambda: 5.0, sleep=lambda seconds: None)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AAC_EVENTS", None)
            if events_on:
                os.environ["AAC_EVENTS"] = "1"
            with contextlib.redirect_stdout(out), patch.object(fast, "time", frozen):
                try:
                    fast.execute(p, "audit", list(rest))
                except SystemExit as exit_:
                    code = exit_.code
        lines = out.getvalue().splitlines()
        human = "\n".join(line for line in lines if not events.is_event(line))
        sent = [events.parse_data(line) for line in lines if events.is_event(line)]
        return code, human, sent

    def test_cli_argument_and_expect_validation_errors(self):
        p = self.make_phone(xml_page())
        with self.assertRaises(RuntimeError) as cm_no_recipe:
            fast.run_audit(p, ["--ref"])
        self.assertEqual(str(cm_no_recipe.exception), "需要指定机型脚本路径（.toml）")
        with self.assertRaises(RuntimeError) as cm_no_expect:
            fast.run_audit(p, [str(self.recipe), "--expect"])
        self.assertEqual(str(cm_no_expect.exception), "--expect 需要指定 JSON 文件路径")

        for bad in ("123", '{"页": "不是列表"}', '{"页": [1]}', "[1]"):
            bad_path = self.dir / "bad.json"
            bad_path.write_text(bad, encoding="utf-8")
            with self.assertRaises(ValueError):
                fast.load_expect_file(str(bad_path))

    def test_locked_phone_returns_two_and_build_mismatch_uses_audit_safe_mode_note(self):
        p_locked = self.make_phone(xml_page())
        p_locked.conn.wait_unlocked = lambda *a, **k: False
        code, human, _ = self.invoke_execute(p_locked, [str(self.recipe)])
        self.assertEqual(code, 2)
        self.assertEqual(p_locked.screen.captures.task, "audit")
        self.assertEqual(human, "✗ 手机一直锁屏，本步骤没有执行。请解锁手机、保持亮屏后重试")

        p_mismatch = self.make_phone(
            xml_page(switch_node("个性化推荐", False, 400), switch_node("热搜榜", False, 600),
                     switch_node("摇一摇广告", False, 800), switch_node("开屏广告", False, 1000)),
            build="18.0.0.2",
        )
        code2, human2, _ = self.invoke_execute(p_mismatch, [str(self.recipe)])
        self.assertEqual(code2, 0)
        self.assertTrue(p_mismatch.safe_mode)
        self.assertIn(
            "⚠ 机型脚本是按 17.0.0 录的，这台是 18.0.0.2：用安全模式复查（只核点名的开关），没找到的段会快速跳过",
            human2,
        )

    def test_full_audit_returns_zero_when_confirmed_even_with_reverted_missing_and_greyed(self):
        tree = xml_page(
            switch_node("个性化推荐", True, 400),
            switch_node("摇一摇广告", True, 800, enabled=False),
            switch_node("开屏广告", False, 1000),
        )
        p = self.make_phone(tree)
        code, human, sent = self.invoke_execute(p, [str(self.recipe), "--ref"])
        self.assertEqual(code, 0)
        self.assertTrue(p.safe_mode)
        self.assertIn("守护复查跑完：被改回 1 项，找不到 1 项，灰的 1 项，未确认 0 项，0 秒", human)
        summary = sent[-1]
        self.assertEqual(
            summary,
            {
                "kind": "guard_audit",
                "summary": True,
                "reverted": [["第一页", "个性化推荐"]],
                "missing": [["第一页", "热搜榜"]],
                "greyed": [["第一页", "摇一摇广告"]],
                "unconfirmed": [],
                "failed_steps": [],
            },
        )

    def test_expect_dict_and_flat_list_reconcile_full_vs_partial_runs(self):
        # 故意不摆「热搜榜」：无 --expect 时它会进 missing，给了按页字典后以期望表为准不误报
        tree = xml_page(
            switch_node("个性化推荐", False, 400),
            switch_node("摇一摇广告", False, 800),
            switch_node("开屏广告", False, 1000),
        )
        expect_dict = self.dir / "expect_dict.json"
        expect_dict.write_text(
            json.dumps({"第一页": ["个性化推荐"], "未进页": ["隐藏广告"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        # 全量运行：字典权威覆盖脚本里的「热搜榜/摇一摇广告」，且把没进到的「未进页」计入 missing
        p_full = self.make_phone(tree)
        code, _, sent = self.invoke_execute(p_full, ["--expect", str(expect_dict), str(self.recipe)])
        self.assertEqual(code, 0)
        self.assertEqual(sent[-1]["missing"], [["未进页", "隐藏广告"]])

        # 单段过滤运行（partial=True）：未跑的段不报成 missing，且 `--expect` 放在末尾同样解析
        p_part = self.make_phone(tree)
        code_part, _, sent_part = self.invoke_execute(
            p_part, [str(self.recipe), "第一段", "--expect", str(expect_dict)]
        )
        self.assertEqual(code_part, 0)
        self.assertEqual(sent_part[-1]["missing"], [])

        # 扁平数组 `--expect`：第一页不会把第二页的「开屏广告」误报为本页缺项，全量汇总时统一核出「全局缺失项」
        expect_list = self.dir / "expect_list.json"
        expect_list.write_text(
            json.dumps(["个性化推荐", "开屏广告", "全局缺失项"], ensure_ascii=False),
            encoding="utf-8",
        )
        p_flat = self.make_phone(tree)
        code_flat, _, sent_flat = self.invoke_execute(p_flat, [str(self.recipe), "--expect", str(expect_list)])
        self.assertEqual(code_flat, 0)
        self.assertEqual(sent_flat[0]["missing"], [])
        self.assertEqual(sent_flat[-1]["missing"], [["", "全局缺失项"]])

    def test_skips_failures_and_device_lost_accounting(self):
        p = self.make_phone(xml_page())

        def fake_run(_path, phone, only=()):
            self.assertEqual(only, ["指定段"])
            rt = recipe_runtime.Runtime(phone, only=only)

            @rt.step("指定段")
            def s1():
                raise recipe_runtime.MissingPackage("本机没有安装 com.demo")

            rt.run()
            return SimpleNamespace(rt=rt)

        with patch.object(fast.recipe_loader, "run", side_effect=fake_run):
            code, _, sent = self.invoke_execute(p, [str(self.recipe), "指定段"])
        self.assertEqual(code, 0)
        self.assertEqual(sent[-1]["unconfirmed"], [])

        # 非未安装类的跳过、返回 False 与异常都进 unconfirmed，退出码为 1
        p_fail = self.make_phone(xml_page())

        def fake_fail(_path, phone, only=()):
            rt = recipe_runtime.Runtime(phone)

            @rt.step("未装视频")
            def s0():
                rt.skip("本机未安装视频")

            @rt.step("协议阻断")
            def s1():
                rt.skip("出现协议或权限申请，不代为同意")

            @rt.step("半途返回假")
            def s2():
                return False

            @rt.step("入口报错")
            def s3():
                raise RuntimeError("未找到入口「设置」")

            rt.run()
            return SimpleNamespace(rt=rt)

        with patch.object(fast.recipe_loader, "run", side_effect=fake_fail):
            code_fail, _, sent_fail = self.invoke_execute(p_fail, [str(self.recipe)])
        self.assertEqual(code_fail, 1)
        self.assertEqual(
            sent_fail[-1]["unconfirmed"],
            [
                ["协议阻断", "出现协议或权限申请，不代为同意"],
                ["半途返回假", "段落未完成"],
                ["入口报错", "未找到入口「设置」"],
            ],
        )
        self.assertEqual(sent_fail[-1]["failed_steps"], ["入口报错"])

        # 断线前已有其他段的 unconfirmed 时，断线原因仍须写入并立即 flush
        p_lost = self.make_phone(xml_page())
        p_lost.toggler.audit.unconfirmed.append(("前序页", "入口未找到"))
        p_lost.screen.captures.step = "当前段"

        class FlushTracker(io.StringIO):
            def __init__(self):
                super().__init__()
                self.flushes = 0

            def flush(self):
                self.flushes += 1
                super().flush()

        tracker = FlushTracker()
        frozen = SimpleNamespace(time=lambda: 5.0, sleep=lambda seconds: None)
        with patch.object(fast.recipe_loader, "run", side_effect=adb_link.DeviceLost("连接断了")), \
             patch.dict(os.environ, {"AAC_EVENTS": "1"}), \
             patch.object(fast, "time", frozen), \
             contextlib.redirect_stdout(tracker):
            with self.assertRaises(SystemExit) as caught:
                fast.execute(p_lost, "audit", [str(self.recipe)])
        self.assertEqual(caught.exception.code, 1)
        self.assertGreaterEqual(tracker.flushes, 2)
        out_lines = tracker.getvalue().splitlines()
        human_lost = "\n".join(line for line in out_lines if not events.is_event(line))
        event_lost = [events.parse_data(line) for line in out_lines if events.is_event(line)][-1]
        self.assertIn("守护复查中断：0 秒", human_lost)
        self.assertIs(event_lost["summary"], True)
        self.assertTrue(event_lost["interrupted"])
        self.assertEqual(
            event_lost["unconfirmed"],
            [["前序页", "入口未找到"], ["当前段", "连接断了"]],
        )


if __name__ == "__main__":
    unittest.main()
