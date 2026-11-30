#!/usr/bin/env python3
"""「开关所属的那一行」的唯一定义。

行的两副面孔，取决于布局：
  结构（line / own）—— 从起点往上，到可点 / 可勾选的控件，或到滚动列表的直接子项为止；
      容器里不止一个开关时，收窄到最内层含开关的那个（卡片里排着几个渠道）。
  几何（title_of）—— 平铺列表里标题和开关是兄弟节点，结构给不出容器，标题只能按竖直距离挑：
      容器矮取最上方的文字，容器高取离开关最近的文字。

两个投影共享 bounds() 与 switches_in()，但不互相调用：标题规则一旦去问结构行，
「开关在卡片内小行、卡片本身可点」这类布局会改判，那是另一类行为变化。

术语：行 = 开关所属的那一条；卡片 = 一个容器里排着好几行的控件；内联布局 = 渠道行自带开关。
"""
import re
from collections.abc import Callable, Iterable, Mapping
from typing import TypeAlias, cast
from xml.etree.ElementTree import Element

# 顶部带阈值归 tool/geometry.py（#1431）：这里显式 re-export，`named_nodes` 的默认值与
# `summary()` 都取它，`from row import TOP_BAND` 的老调用点不必改。
from geometry import SHORT_CONTAINER_MAX, TOP_BAND as TOP_BAND

Bounds: TypeAlias = tuple[int, int, int, int]
Point: TypeAlias = tuple[int, int]

BOUNDS = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
LISTS = re.compile(r"ListView|RecyclerView|ScrollView", re.I)
SWITCH_ROW_DEPTH = 6
PATH_DEPTH = 8
SKELETON_ANCHORS = 8       # 同名节点最多取这么多：华为把分组名写进列表时会满屏同名（#287）
SKELETON_ROW = 40          # 单个锚点保留的行子树节点数
SKELETON_NODES = 80        # 一份骨架的节点上限：一屏朴素全量 18–30KB，会顶爆上报日志的 2 万字预算
SKELETON_BYTES = 4096      # 单份字符上限，与节点上限双保险

# 缺属性时的空值只经这一处给出（#1536）：`.get(key) or ""` 一类的占位串变异在真实 dump
# 上区分不出来，常量本身不产生 mutant。
_BLANK = ""
STATE_WORDS = ("开", "关", "已开启", "已关闭", "开启", "关闭", "ON", "OFF",
               "开启，开关", "关闭，开关", "已开启，开关", "已关闭，开关", "开启，按钮", "关闭，按钮")
# vivo 把开关状态拼进标题尾部：「个性化推荐，开启」关掉后变「个性化推荐，关闭」，按原标题
# 核对会扑空（#565）。与 STATE_WORDS 同一份词表派生的后缀（全角/半角逗号 + 状态词）：
# 只剥「，状态词」结尾且剥出非空。标题产出处（title_of）统一调用，别处不再各自处理。
STATE_SUFFIXES = tuple(f"，{word}" for word in STATE_WORDS) + tuple(f",{word}" for word in STATE_WORDS)


def strip_state_suffix(title: str) -> str:
    for suffix in STATE_SUFFIXES:
        if title.endswith(suffix) and len(title) > len(suffix):
            return title[:-len(suffix)].rstrip()
    return title


def bounds(node: Element) -> Bounds:
    m = BOUNDS.match(node.get("bounds", _BLANK))
    # typeshed 把正则分组标成变长 tuple；BOUNDS 固定四组整数，这里收窄回四元组。
    return cast(Bounds, tuple(map(int, m.groups()))) if m else (0, 0, 0, 0)


def icon_hit(node):
    """这个节点是不是设置入口（齿轮图标，或文字正好是「设置」）。

    只认正好是「设置」的描述 / 正文：商店「我的」页有一行正文「去功能设置里重新开启」，
    主题商店有「设置壁纸」，按包含匹配会先命中它们、点进别的子页（#305 / #374）。
    id 只认末段里以 setting 开头的词：securitySettingSwitchLayout 的 setting 前面粘着
    security，那是应用安全检测入口，不该算。
    """
    words = ("设置", "settings", "setting")
    if (node.get("content-desc") or _BLANK).strip().lower() in words:
        return True
    if (node.get("text") or _BLANK).strip().lower() in words:
        return True
    rid = (node.get("resource-id") or _BLANK).lower().rsplit("/", 1)[-1]
    return rid.startswith("setting") or "_setting" in rid


def residual_note(label, sep="——"):
    """查找失败时挂在说明后面的那句「屏上还挂着没点掉的确认框「X」」；没有确认框时是空串。

    `label` 是调用方读到的确认按钮文字（`Screen.residual_confirm()`）。这个函数不读屏、不点击——
    拨动与导航都调用它，导航因此不必认识拨动那一侧（#557、ADR-0033）。"""
    return f"{sep}屏上还挂着没点掉的确认框「{label}」" if label else ""


def ident(node):
    """同一个控件在 dump 里的身份：resource-id、文字（text / content-desc）、类名与坐标。
    华为 HarmonyOS 4 会把同一个控件吐出两次，这四项全同才算同一个（#510）；
    只看坐标会把双列布局里左右对齐的两个控件并掉，所以四项都要算。
    类名不能省：自绘开关把无 id、无文字的容器与真开关叠在同一坐标上，
    少了类名就会把 checkable 的那个并掉，整页开关读成 0 个（#531）。"""
    return (node.get("resource-id") or _BLANK,
            (node.get("text") or node.get("content-desc") or _BLANK).strip(),
            node.get("class") or _BLANK,
            node.get("bounds") or _BLANK)


def unique(nodes: Iterable[Element]) -> list[Element]:
    """去掉 dump 里重复出现的同一个控件，保留先读到的那份。"""
    seen, out = set(), []
    for node in nodes:
        key = ident(node)
        if key not in seen:
            seen.add(key)
            out.append(node)
    return out


def line(node: Element | None, parents: Mapping[Element, Element], max_depth: int | None = None) -> Element | None:
    """文字所在的行。ListView 的行常常不可点（点击由列表处理），到列表的直接子项为止。
    max_depth 是往上检查的节点数上限（含起点）；None 表示一直找到根节点。"""
    seen = 0
    while node is not None and (max_depth is None or seen < max_depth):
        if node.get("clickable") == "true" or node.get("checkable") == "true":
            return node
        parent = parents.get(node)
        if parent is not None and (parent.get("scrollable") == "true"
                                   or LISTS.search(parent.get("class") or _BLANK)):
            return node
        node = parent
        seen += 1
    return None


def is_switch(node):
    """开关控件本体。RadioButton 是互斥选项、不是开关，拨它等于替用户改选另一项。"""
    return node.get("checkable") == "true" and "RadioButton" not in (node.get("class") or _BLANK)


def switches_in(node: Element, on_screen: Callable[[Element], bool]) -> list[Element]:
    """node 子树里的开关。node 自己不算——问的是「一行里有几个开关」。
    同一个开关被 dump 吐出两份时只算一个，否则一行会被读成「开关 2 个」而放弃（#510）。"""
    return unique([x for x in node.iter() if x is not node and is_switch(x) and on_screen(x)])


def switch_class(node: Element) -> bool:
    """类名里带 Switch 的控件（含各家 HwSwitch）；TextSwitcher 是文字轮播，不是开关。"""
    cls = node.get("class") or _BLANK
    return "Switch" in cls and "Switcher" not in cls


def disabled_at(root: Element, xy: Point, depth: int = SWITCH_ROW_DEPTH) -> bool:
    """点这个位置拨的是不是一个灰掉的开关：落点上的开关控件，或它往上 depth 层以内的所在行，
    带 enabled="false" 就算。灰态可能落在整张卡片上，也可能只落在内层 Switch 上，两边都认（#333）。
    灰掉的开关点了也不会变（多由上级开关禁用），调用方据此不点、也不报成拨不动。
    visible-to-user="false" 的节点不算：折叠屏合上时 dump 里留着另一块屏的副本，会盖住真实落点（Issue #2）。"""
    parents = {c: p for p in root.iter("node") for c in p}
    for n in root.iter("node"):
        if n.get("visible-to-user") == "false":
            continue
        if n.get("checkable") != "true" and not switch_class(n):
            continue
        l, t, r, b = bounds(n)
        if not (l <= xy[0] <= r and t <= xy[1] <= b):
            continue
        cur: Element | None = n
        steps = 0
        while cur is not None and steps <= depth:
            if cur.get("enabled") == "false":
                return True
            cur = parents.get(cur)
            steps += 1
    return False


def control(node: Element, on_screen: Callable[[Element], bool]) -> Element:
    """开关控件的本体。checkable 标在整张卡片上时，卡片中心落在标题与开关之间的空白里，点它不生效；
    取卡片里最内层的开关类控件。同一层出现不止一个时认不出是哪一个，退回卡片自己。"""
    depth, found = -1, []
    stack = [(node, 0)]
    while stack:
        cur, d = stack.pop()
        if cur is not node and switch_class(cur) and on_screen(cur):
            if d > depth:
                depth, found = d, [cur]
            elif d == depth:
                found.append(cur)
        stack.extend((child, d + 1) for child in cur)
    return found[0] if len(found) == 1 else node


# 同一水平带：两列卡片里的开关、整行可点与行内开关，中心线高差都不到这个像素数
SAME_LINE = 30


def same_line(a, b):
    """两条 bounds 是否在同一水平带上。"""
    return abs((a[1] + a[3]) // 2 - (b[1] + b[3]) // 2) < SAME_LINE


def same_row(a, b, title_a, title_b):
    """同一水平带上的两个候选是不是同一个开关：x 区间重叠（整行可点 + 行内开关）或有一边读不出标题时
    算同一个，只留最靠右的那个；两列卡片的 x 区间分开、各自有标题，是两个开关。"""
    if not (title_a and title_b):
        return True
    return a[0] < b[2] and b[0] < a[2]


def dedupe[*Rest](items: Iterable[tuple[str, bool, Bounds, *Rest]]) -> list[tuple[str, bool, Bounds, *Rest]]:
    """同一行只留最靠右的候选：整行可点与行内开关会各读到一个，整行那个的落点是卡片中心。
    items 与返回都是 [(标题, checked, bounds, …)]；前三项之外的东西原样带着走（#608 的标题落点），
    保留哪一条就留哪一条的。两列各自成行，都保留。"""
    rows: list[tuple[str, bool, Bounds, *Rest]] = []
    for sw in sorted(items, key=lambda s: (s[2][1] + s[2][3]) // 2):
        if rows and same_line(rows[-1][2], sw[2]):
            if same_row(rows[-1][2], sw[2], rows[-1][0], sw[0]):
                if (sw[2][0] + sw[2][2]) // 2 > (rows[-1][2][0] + rows[-1][2][2]) // 2:
                    # `(rows[-1][0],) + sw[1:]` 保持第 0 项外的尾部原样；mypy 1.18 对可变元组的切片拼合收不回原形状。
                    rows[-1] = sw if sw[0] else cast(tuple[str, bool, Bounds, *Rest], (rows[-1][0],) + sw[1:])
            else:
                rows.append(sw)
        else:
            rows.append(sw)
    return rows


def own(
    node: Element,
    parents: Mapping[Element, Element],
    on_screen: Callable[[Element], bool],
    max_depth: int | None = None,
) -> tuple[Element | None, list[Element]]:
    """node 所在的行和行里的开关。行里不止一个开关时（几个渠道排在同一张卡片里），
    从 node 往上找第一个含开关的控件；它只含一个开关才算这一行。
    行里仍然不止一个开关时照样返回，由调用方决定是放弃还是按别的方式挑。"""
    container = line(node, parents, max_depth)
    if container is None:
        return None, []
    boxes = switches_in(container, on_screen) or (
        [container] if container.get("checkable") == "true" else [])
    inner: Element | None = node
    while len(boxes) > 1 and inner is not None and inner is not container:
        found = switches_in(inner, on_screen)
        if found:
            return inner, found
        inner = parents.get(inner)
    return container, boxes


def switch_row(node, parents, depth=SWITCH_ROW_DEPTH):
    """文字所在的那一行里有开关：这一行是开关，不是导航入口。
    只看结构：调用方 find() 已经自己筛过可视区域，这里不重复筛。"""
    _, boxes = own(node, parents, lambda _: True, depth)
    return any("RadioButton" not in (n.get("class") or _BLANK) for n in boxes)


def named_nodes(
    root: Element,
    on_screen: Callable[[Element], bool],
    name: str,
    screen_h: int,
    top_band: float = TOP_BAND,
    systemui_text: bool = False,
) -> list[tuple[str, Bounds, Element]]:
    """按名字筛「可能是这一行」的文字节点：[(文字, bounds, 节点)]。

    与 `Screen.texts()` 同一套取值，再叠三条认行的前置筛选：名字完全相等、顶边不在顶部带
    （`screen_h * top_band`）内、不是开关本体（checkable="true" 的节点，它的无障碍标签
    常常也是这个名字）。文字取 text 或 content-desc 去掉首尾空白；同一个控件在 dump 里
    吐出两次只算一次；`on_screen` 为假的不算（折叠屏合上时留下的另一块屏）；`systemui_text`
    为假时不算 com.android.systemui 的文字，与 `Screen` 上那个同名读屏开关同义——vivo 的
    通知页整页挂在那里，`_focus()` 会把它置真。

    纯函数：不读屏、不点击、不认识渠道语义。行高上限、行内开关数、同名行取舍由调用方按
    `own()` 的结果判定；`on_screen` 是调用方与 `own()` 共用的那份可视判定。"""
    out = []
    for n in unique(root.iter("node")):
        if n.get("package") == "com.android.systemui" and not systemui_text:
            continue
        text = (n.get("text") or n.get("content-desc") or _BLANK).strip()
        if not text or text != name:
            continue
        box = bounds(n)
        if box[1] < screen_h * top_band or n.get("checkable") == "true" or not on_screen(n):
            continue
        out.append((text, box, n))
    return out


def title_label(
    switch: Element,
    parents: Mapping[Element, Element],
    on_screen: Callable[[Element], bool],
    screen_h: int,
    max_depth: int = SWITCH_ROW_DEPTH,
) -> tuple[str, Element | None]:
    """(标题, 标题文字的节点)：往上找到第一个带文字的祖先。容器矮（就是一行）时分不清标题和说明，
    取最上面那段；容器高（是一整张列表）时取竖直方向离开关最近的文字。两种都不取「贴着另一个开关」的
    文字——它是别的开关行的标题，本行没有文字时宁可空着（#1448）。
    行里没有别的文字时标题退回开关自己的无障碍标签，节点为 None——那样的行没有独立的标题可点。"""
    _, t, _, b = bounds(switch)
    cy = (t + b) // 2
    label = (switch.get("text") or switch.get("content-desc") or _BLANK).strip().split("\n", 1)[0]
    label = label if label not in STATE_WORDS else ""

    def gap(c):
        # 候选是 (上, 左, 下, 文字, 节点)：竖直距离按上 / 下边界算，跟左边框没有关系
        return 0 if c[0] <= cy <= c[2] else min(abs(c[0] - cy), abs(c[2] - cy))

    def beside_other(c, others):
        # 文字的竖直带正好穿过另一个开关的中心线、却不穿过本开关：它是那一行的标题（#1448）
        return not (c[0] <= cy <= c[2]) and any(c[0] <= oy <= c[2] for oy in others)

    title, node, chosen = "", switch, None
    for _ in range(max_depth):
        # 有自己的可访问标签时，不从包含多个开关的公共列表借用相邻行标题。
        # 这里数的是控件类名里的 Switch（含各家 HwSwitch），问的是「这是不是一张公共列表」；
        # 与 switches_in 判「这是不是一个能拨的开关」是两个问题，不要合并。
        if label and node is not switch and sum(
                1 for x in node.iter("node") if switch_class(x) and on_screen(x)) > 1:
            title = label
            break
        cand = []
        for x in node.iter("node"):
            tx = (x.get("text") or x.get("content-desc") or _BLANK).strip().split("\n", 1)[0]
            if x is switch or not tx or tx in STATE_WORDS:
                continue
            xl, xt, xr, xb = bounds(x)
            if xb <= xt or not on_screen(x):
                continue
            cand.append((xt, xl, xb, tx, x))
        # 本行没有文字时不跨行借别的开关行的标题：华为应用通知页的总开关那一行没有文字，
        # 同一张卡片里第一个渠道的名字会被当成它的标题，`only 营销通知` 就点中了总开关（#1448）。
        # 同一水平带上的开关（整行可点 + 行内开关）是这一行自己，不算别的开关行。
        others = []
        for x in node.iter("node"):
            if x is switch or not is_switch(x) or not on_screen(x):
                continue
            box = bounds(x)
            if not same_line(box, (0, t, 0, b)):
                others.append((box[1] + box[3]) // 2)
        if others:
            cand = [c for c in cand if not beside_other(c, others)]
        if cand:
            pl, pt, pr, pb = bounds(node)
            if pb - pt <= max(screen_h * SHORT_CONTAINER_MAX, (b - t) * 3):
                best = min(cand, key=lambda c: c[:4])
            else:
                best = min(cand, key=lambda c: (gap(c), c[0], c[3]))
                if gap(best) > max(60, b - t):
                    break
            title, chosen = best[3], best[4]
            break
        parent = parents.get(node)
        if parent is None:
            break
        node = parent
    return title or label, chosen


def title_of(switch, parents, on_screen, screen_h, max_depth=SWITCH_ROW_DEPTH):
    """开关所在那一行的标题（规则见 `title_label`）。"""
    # 状态尾缀在产出处剥掉（#565）：plan_switches / off / retry / wrong 拿到的标题
    # 与状态无关，回读核对不再扑空。
    return strip_state_suffix(title_label(switch, parents, on_screen, screen_h, max_depth)[0])


def title_hit(
    switch: Element,
    parents: Mapping[Element, Element],
    on_screen: Callable[[Element], bool],
    screen_h: int,
    max_depth: int = SWITCH_ROW_DEPTH,
) -> tuple[str, Point | None]:
    """(标题, 标题文字的落点)：点它等于点整行标题。只认行标题的页面点开关本体不拨，
    `off()` 在回读没变时改点这里（#608）。行里没有独立标题时落点为 None。"""
    title, node = title_label(switch, parents, on_screen, screen_h, max_depth)
    if node is None:
        return strip_state_suffix(title), None
    l, t, r, b = bounds(node)
    return strip_state_suffix(title), ((l + r) // 2, (t + b) // 2)


def path(node: Element | None, parents: Mapping[Element, Element], depth: int = PATH_DEPTH) -> list[tuple[str, str, int]]:
    """从 node 往上的控件链数据：(类名, 'cs' 标志, 子树里的开关数)。到滚动容器为止，不含页面文字。"""
    out = []
    while node is not None and len(out) < depth:
        flags = ("c" if node.get("clickable") == "true" else "") + (
            "s" if node.get("scrollable") == "true" else "")
        out.append((node.get("class") or "node", flags,
                    sum(x.get("checkable") == "true" for x in node.iter())))
        if node.get("scrollable") == "true" or LISTS.search(node.get("class") or _BLANK):
            break
        node = parents.get(node)
    return out


def link(node: Element | None, parents: Mapping[Element, Element], depth: int = PATH_DEPTH) -> str:
    """控件链的显示形式：类名、可点 c / 可滚动 s、子树里的开关数。不含页面文字，适配新系统靠它。"""
    return "结构 " + " < ".join(
        f"{(cls or 'node').rsplit('.', 1)[-1]}{':' + flags if flags else ''}#{count}"
        for cls, flags, count in path(node, parents, depth))


def summary(root, screen_w, screen_h):
    """页面结构摘要（不含页面文字）：顶部标题数、开关数、一条控件链。
    入口没找到时用它区分「页面还没画完」和「入口确实没了」（#331）。
    与 Phone.texts() / switches() 同一套过滤：状态栏文字、折叠屏合上后的内屏残留、互斥单选都不算。"""
    all_nodes = list(root.iter("node"))
    nodes = unique(all_nodes)       # 重复吐出的同一个控件只算一次，否则标题数与开关数翻倍（#510）
    parents = {c: n for n in all_nodes for c in n}

    def shown(n):
        l, t, r, b = bounds(n)
        cx, cy = (l + r) // 2, (t + b) // 2
        return (r > l and b > t and 0 <= cx < screen_w and 0 <= cy < screen_h
                and n.get("package") != "com.android.systemui")

    def in_list(n):
        cur = parents.get(n)
        while cur is not None:
            if cur.get("scrollable") == "true" or LISTS.search(cur.get("class") or _BLANK):
                return True
            cur = parents.get(cur)
        return False

    titles = sum(1 for n in nodes if shown(n) and not in_list(n)
                 and (n.get("text") or n.get("content-desc") or _BLANK).strip()
                 and bounds(n)[1] < screen_h * TOP_BAND)
    switches = sum(1 for n in nodes if shown(n) and is_switch(n))
    anchor = next((n for n in nodes if shown(n) and is_switch(n)), None)
    if anchor is None:
        anchor = next((n for n in nodes if shown(n)
                       and (n.get("text") or n.get("content-desc") or _BLANK).strip()), None)
    out = f"标题 {titles} 个，开关 {switches} 个"
    return out + ("；" + link(anchor, parents) if anchor is not None else "")


def skeleton(root, name, screen_w, screen_h, focus=""):
    """脱敏页面骨架（#428）：只含结构，不含页面文字。

    回答的是「这一行为什么没认出来」，不是「整页长什么样」：以文字 / content-desc 命中渠道名的
    节点为锚，带它的祖先链与所在行的子树；一个锚都没有时退回带开关的行，再退回屏内前 40 个节点。
    bounds 用屏宽高的百分比，不同分辨率之间才能比较；N / M / P 三个字面就是「名字挂在哪」的答案。"""
    name = re.sub(r"\s+", " ", (name or _BLANK).strip())
    focus = re.sub(r"\s+", " ", (focus or _BLANK).strip())
    all_nodes = list(root.iter("node"))
    nodes = unique(all_nodes)
    if not nodes or screen_w <= 0 or screen_h <= 0:
        return ""
    parents = {c: n for n in all_nodes for c in n}

    def depth_of(n):
        found = 0
        while parents.get(n) is not None:
            n = parents[n]
            found += 1
        return found

    depth = {n: depth_of(n) for n in nodes}
    host = focus.partition("/")[0]
    # vivo 的渠道页本身挂在 systemui 下：只有焦点页是别的应用时，systemui 的节点才是状态栏
    hide_systemui = bool(host) and host != "com.android.systemui"

    def shown(n):
        if n.get("visible-to-user") == "false":
            return False
        if hide_systemui and n.get("package") == "com.android.systemui":
            return False
        l, t, r, b = bounds(n)
        cx, cy = (l + r) // 2, (t + b) // 2
        return r > l and b > t and 0 <= cx < screen_w and 0 <= cy < screen_h

    def sides(n):
        return (n.get("text") or _BLANK).strip(), (n.get("content-desc") or _BLANK).strip()

    visible = [n for n in nodes if shown(n)]
    exact = [n for n in visible if name and name in sides(n)]
    partial = [n for n in visible if name and any(name in s for s in sides(n))]
    anchors = (exact or partial)[:SKELETON_ANCHORS]

    picked = set()

    def take(node, subtree=0):
        chain, cur = [], node
        while cur is not None:
            chain.append(cur)
            cur = parents.get(cur)
        picked.update(id(x) for x in chain)
        if subtree:
            picked.update(id(x) for x in list(node.iter("node"))[:subtree])

    if anchors:
        how = f"名{len(anchors)}" if exact else f"含{len(anchors)}"
        for n in anchors:
            container, _ = own(n, parents, shown)
            take(container if container is not None else n, SKELETON_ROW)
    else:
        rows, seen = [], set()
        for n in visible:
            if n.get("checkable") != "true" or "RadioButton" in (n.get("class") or _BLANK):
                continue                     # 互斥选项不是开关（与 switches_in / Phone.switches 同一判据）
            container, _ = own(n, parents, shown)
            container = container if container is not None else n
            if id(container) not in seen:
                seen.add(id(container))
                rows.append(container)
        if rows:
            rows = rows[:3]
            how = f"回退列表{len(rows)}"
            for container in rows:
                take(container, SKELETON_ROW)
        else:
            how = f"回退前{min(40, len(visible))}"
            picked.update(id(x) for x in visible[:40])

    chosen = [n for n in nodes if id(n) in picked][:SKELETON_NODES]
    pruned = max(0, len(picked) - len(chosen))
    if not chosen:
        return ""

    def pct(value, total):
        return str(max(0, min(100, int(value * 100 / total))))

    def short_id(n):
        value = (n.get("resource-id") or _BLANK).strip()
        if ":id/" not in value:
            return ""        # 没有 :id/ 的非标准值不保：可能带任意文字，违反「骨架不含页面文字」
        value = value.rsplit(":id/", 1)[-1].strip()
        return value[:40] + "…" if len(value) > 40 else value

    def flags(n):
        text, desc = sides(n)
        out = ""
        for letter, on in (
                ("c", n.get("clickable") == "true"),
                ("k", n.get("checkable") == "true"),
                ("v", n.get("checked") == "true"),
                ("s", n.get("scrollable") == "true"),
                ("e", n.get("enabled") == "false"),
                ("T", bool(text)),
                ("D", bool(desc)),
                ("N", bool(name) and text == name),
                ("M", bool(name) and desc == name),
                # P 只标「包含但不相等」：精确命中已有 N / M，混在一起会把 #427 的诊断读反
                ("P", bool(name) and ((name in text and text != name) or (name in desc and desc != name)))):
            out += letter if on else ""
        return out

    def node_line(n):
        l, t, r, b = bounds(n)
        cls = (n.get("class") or _BLANK).rsplit(".", 1)[-1] or "node"
        parts = [str(depth[n]), cls,
                 ",".join((pct(l, screen_w), pct(t, screen_h), pct(r, screen_w), pct(b, screen_h)))]
        mark = flags(n)
        if mark:
            parts.append(mark)
        rid = short_id(n)
        if rid:
            parts.append("id=" + rid)
        return " ".join(parts)

    def header(count, cut):
        return (f"骨架 v1 页={focus or '未知页面'} 目标={name or '无'} 锚={how}"
                f" 节点={count} 剪枝={cut} 屏={screen_w}x{screen_h}")

    body = [node_line(n) for n in chosen]
    while body:
        text = "\n".join([header(len(body), pruned)] + body)
        if len(text) <= SKELETON_BYTES:
            return text
        body.pop()
        pruned += 1
    return ""
