# 猎聘搜索先收紧、当批最多重搜一次 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 猎聘每次搜索先用收紧的条件，结果超过 500 人时先收紧重搜一次再看人；找人页支持的条件（年龄、性别除外）都能由管理员设置。

**Architecture:** `liepin_search_plan.py` 用“档位”（−2 到 +1）替换按连续次数收紧的 `LADDER`／`LOOSEN`，档位由上一次搜索的结果数推出、随 `search_run` 审计保存。`liepin_search.open_list` 在读卡片前判断要不要重搜。岗位页的固定条件增加字段，选项由一条维护代办从页面读回，保存流程不变。

**Tech Stack:** Python 3.12、jsonschema、pytest；前端原生 JS（测试用 node）。

**Spec:** `docs/superpowers/specs/2026-12-23-liepin-narrow-search-design.md`

## Global Constraints

- 目标 50–500 人：沿用 `MIN_RESULTS = 50`、`GOOD_MAX = 500`；“超过”是 `> 500`，“太少”是 `< 50`。
- 每批最多搜 2 次（`MAX_SEARCHES = 2` 不变），收紧重搜与 0 人放宽合计。
- 重搜前本小时和今天的页面操作都要剩至少 50 次；整页跳转沿用 `SEARCH_NAV_NEED + DETAIL_NAV_NEED`。
- 管理员固定的字段，任何档位都不改。
- 选项文字只从页面读取，不写死在代码里；年龄、性别的选项也不读。
- 代码、提示词不写任何岗位或行业的词；年龄、性别永不作条件。
- 送模型的岗位资料先经 `redact`；不送候选人信息。
- 不改首聊额度、必须项初筛、话术、BOSS 找人；不新增依赖。
- 跟随文件原有的紧凑写法，不重排；新测试名带 `_12_23`，注释写明现场。
- 只用 `.venv/bin/python`。提交信息用英文祈使句，不加署名行。不推送。

## Review Focus

1. 第一次搜到 3000+，重定条件时模型不可用：用第一次的结果继续，不让整批失败。→ Task 2 `test_wide_result_is_kept_when_replanning_fails_12_23`
2. 工作地点只写“武汉”：城市要能到模型。→ Task 1 `test_plain_city_location_reaches_the_model_12_23`
3. 上线后第一批，历史里只有没有档位的 3000+ 旧记录：从 0 档开始，不报错。→ Task 1 `test_next_level_12_23`
4. 管理员在城市框填“武汉、长沙”或“武汉市”：前者拒绝并说明，后者按“武汉”保存。→ Task 3 `test_preset_city_is_one_plain_name_12_23`
5. 管理员取消固定的期望城市，下一批正好沿用上次条件：不能残留。→ Task 5 `test_reused_conditions_drop_unfixed_admin_fields_12_23`
6. 收紧重搜后变成 0 人：这一批正常结束，不搜第 3 次，下一批降档。→ Task 2 `test_retry_that_finds_nobody_ends_the_batch_12_23`

---

### Task 1: 档位、提示词与工作地点

**Files:**
- Modify: `cloakup/liepin_search_plan.py`（`SYSTEM`、`LADDER`／`LOOSEN`／`ACTIVE_RECENT` 一段、`run_history`、`adjust`、`build_payload`、`plan_search`）
- Test: `tests/test_liepin_search_plan.py`

**Interfaces:**
- Produces:
  - `LEVEL_MIN = -2`、`LEVEL_MAX = 1`、`KEYWORDS_ALL_MAX = 3`
  - `next_level(history: list[dict]) -> int`：只看最后一条 `total` 为整数的记录
  - `adjust(conditions: dict, level: int, fixed=()) -> tuple[dict, list[str]]`
  - `run_history` 的条目在审计 `details['level']` 是整数时带 `'level'`，否则不带这个键
  - `plan_search(manager, case, history, *, llm=None) -> dict` 签名不变，内部用 `next_level(history)`（传入的原始 history，不是 `_history` 过滤后的）
- 删除：`LADDER`、`LOOSEN`、`ACTIVE_RECENT`、`_tail`

- [ ] **Step 1: 写失败测试**

```python
def test_next_level_12_23():
    run = lambda total, level=None: {'total': total, **({} if level is None else {'level': level})}
    assert sp.next_level([]) == 0 and sp.next_level([run(3001)]) == 0      # 旧记录没有档位：从 0 开始
    assert sp.next_level([run(501, 0)]) == 1 and sp.next_level([run(3001, 1)]) == 1
    assert sp.next_level([run(49, 0)]) == -1 and sp.next_level([run(0, -2)]) == -2
    assert [sp.next_level([run(t, -1)]) for t in (50, 500)] == [-1, -1]
    assert sp.next_level([run(3001, 0), run(60, 1)]) == 1                  # 只看最后一次


def test_levels_tighten_and_loosen_12_23():
    base = {**GOOD, 'titles': {'scope': 'all', 'words': ['职位一']}, 'keywords': {'mode': 'any', 'words': ['一', '二', '三', '四']}, 'years': '5-10年', 'active': '示例活跃'}
    zero = sp.adjust(base, 0)[0]
    assert zero == {**base, 'titles': {'scope': 'current', 'words': ['职位一']}, 'keywords': {'mode': 'all', 'words': ['一', '二', '三']}}
    assert sp.adjust(base, 1)[0] == {**zero, 'years': [7, 50]}
    assert sp.adjust({**base, 'years': None}, 1)[0]['years'] is None
    one = sp.adjust(zero, -1)[0]
    assert (one['titles']['scope'], one['keywords']['mode'], one['active']) == ('current', 'any', None)
    two = sp.adjust(zero, -2)[0]
    assert (two['titles']['scope'], two['keywords']['mode'], two['active']) == ('all', 'any', None)
    for level in range(sp.LEVEL_MIN, sp.LEVEL_MAX + 1):
        assert sp.adjust(base, level, fixed=('titles', 'keywords', 'years', 'active')) == (base, [])
        assert sp.checked(sp.adjust(base, level)[0])
    empty = {**base, 'titles': {'scope': 'all', 'words': []}, 'keywords': {'mode': 'any', 'words': []}}
    assert sp.adjust(empty, 0) == (empty, [])


async def test_plain_city_location_reaches_the_model_12_23():
    llm = FakeLLM(GOOD);await sp.plan_search(NS(cases=Cases()), job_case(JOB_B), [], llm=llm)
    assert json.loads(llm.calls[0]['content'])['job']['location'] == '宁德'
    llm = FakeLLM(GOOD);await sp.plan_search(NS(cases=Cases()), job_case({**JOB_B, 'location': ''}), [], llm=llm)
    assert 'location' not in json.loads(llm.calls[0]['content'])['job']


def test_prompt_asks_for_a_narrow_start_12_23():
    for text in ('50 到 500 人', 'job.location', '不限城市', '超过 500'): assert text in sp.SYSTEM
```

同时改现有测试：
- `test_capped_results_tighten_in_a_fixed_order_and_few_results_loosen` 删除，由上面两个取代。
- `test_plan_search_applies_the_ladder_before_admin_fixed_fields`：保留断言，历史条目不带档位也应得到 `['titles_current']`（0 档）。
- `test_run_history_counts_screening_after_each_search`：给第二条审计加 `'level': -1`，期望第二个条目多 `'level': -1`，第一条不变。

- [ ] **Step 2: 确认失败**：`.venv/bin/python -m pytest tests/test_liepin_search_plan.py -q`，新测试因缺 `next_level`、`job.location` 等失败。

- [ ] **Step 3: 实现**
  - `next_level`：最后一条没有整数 `level` → 0；否则 `total > GOOD_MAX` 加 1、`total < MIN_RESULTS` 减 1，限制在上下限内。
  - `adjust` 的步骤名只在真的改动时记：`titles_current`、`keywords_all`、`keywords_trim`、`years_up`、`titles_all`、`keywords_any`、`active_off`。工龄下限沿用 `YEARS_FLOOR`、`YEARS_STEP`、`YEARS_CEILING`，上限写 50。
  - `job.location` 取 `snapshot['location']`，经 `_clean(…, 60)`，空的不带。
  - `level` 不送模型：`_history` 不用改。
  - `SYSTEM` 把“条件要适度收窄……去掉次要限制）。”一句换成下面的原文，其余句子保留：

```text
条件从一开始就要收窄，目标是结果在 50 到 500 人之间：职位名称限定为目前，关键词包含全部并只选两三个最能体现必须项的词，岗位资料有依据时尽量填上工作年限和学历。
job.location 或岗位资料写明工作城市的，city 填那个城市，只填城市名，不带“市”和区县；岗位资料或 admin_note 写明不限城市或可远程的，city 填 null。
history 里最近一次 total 超过 500 时，这次的条件必须比那次更窄；结果为零或不到 50 人时放宽（减少关键词、改为包含任意关键词、去掉次要限制）。
```

- [ ] **Step 4: 确认通过**：同 Step 2 命令，全部 PASS（含 `test_no_industry_words_in_search_code`）。

- [ ] **Step 5: 提交**：`git commit -m "Start Liepin searches narrow and move one level per result"`（只加上面两个文件）

---

### Task 2: 当批最多重搜一次

**Files:**
- Modify: `cloakup/liepin_search.py`（模块开头说明、`_room` 旁、`_why_not`、`open_list`）
- Test: `tests/test_liepin_search.py`

**Interfaces:**
- Consumes: `next_level`、`LEVEL_MAX`、`GOOD_MAX`、`adjust` 的行为（Task 1）
- Produces:
  - `RESEARCH_ACTION_NEED = 50`
  - `_action_room(session, need: int) -> bool`：读 `account_execution.budget_headroom(need, **session._env_kw())`；没有账号或没有这个方法返回 True（与 `_room` 相同的取法）
  - `session._liepin_search['level']: int`
  - `search_run` 审计和 `liepin_search` action 日志多 `level: int`、`narrowed: bool`（这次是不是收紧重搜）
  - 不重搜时 `log('state', type='liepin_search', step='narrow_skipped', case_id=…, reason=…)`，`reason` 为 `navigation`／`actions`／`same`／`plan_unavailable`
  - `_why_not` 新原因 `too_wide`

- [ ] **Step 1: 写失败测试**（`plans` 替身依次给出三组不同条件；`Session`、`CASE`、`NS` 用文件里现有的）

```python
def _audited(s):
    runs = [];s.manager.cases = NS(audit=lambda case, kind, **d: runs.append(d) if kind == 'search_run' else None);return runs


async def test_wide_result_is_searched_once_more_before_reading_people_12_23(plans, monkeypatch):
    # 12-17～12-19 日报：猎聘搜索结果中位数 3000+，每批照样从第 1 页看人。超过 500 人先收紧重搜一次，再读卡片。
    reads = [];real = ls.read_cards
    async def read_cards(session):
        reads.append(session._liepin_search['total']);return await real(session)
    monkeypatch.setattr(ls, 'read_cards', read_cards)
    s = Session(totals=(501, 60));runs = _audited(s)
    assert len(await ls.open_list(s, CASE)) == 4 and reads == [60]
    assert [(r['total'], r['level'], r['narrowed']) for r in runs] == [(501, 0, False), (60, 1, True)]
    assert plans[1][-1]['total'] == 501 and plans[1][-1]['level'] == 0


async def test_result_of_500_is_not_searched_again_12_23(plans):
    s = Session(totals=(500,));await ls.open_list(s, CASE);assert len(plans) == 1


async def test_still_wide_after_the_retry_is_used_12_23(plans):
    s = Session(totals=('3000+', '3000+', 60))
    assert len(await ls.open_list(s, CASE)) == 4 and len(plans) == 2 and s._liepin_search['level'] == 1
    ls.finish(s, 20);assert ls.continuable(s) == 'case1'   # 档位已到头：照旧接着看


async def test_retry_that_finds_nobody_ends_the_batch_12_23(plans):
    s = Session(totals=(3000, 0, 60));runs = _audited(s)
    assert await ls.open_list(s, CASE) == [] and len(plans) == 2
    assert ls.next_level(runs) == 0                        # 1 档搜到 0 人，下一批回到 0 档


@pytest.mark.parametrize('why', ['navigation', 'actions'])
async def test_no_retry_without_budget_and_the_wide_list_is_not_continued_12_23(plans, why):
    s = Session(totals=(3000, 60), left=3 if why == 'navigation' else 6)
    if why == 'actions':s.manager.account_execution.budget_headroom = lambda need, **_kw: need < 50
    assert len(await ls.open_list(s, CASE)) == 4 and len(plans) == 1 and s._liepin_search['level'] == 0
    ls.finish(s, 20);assert ls.continuable(s) is None and ls._why_not(s) == 'too_wide'


async def test_same_conditions_are_not_searched_again_12_23(monkeypatch):
    async def plan_search(manager, case, history, *, llm=None):return COND
    monkeypatch.setattr(ls, 'plan_search', plan_search)
    s = Session(totals=(3000, 60))
    assert len(await ls.open_list(s, CASE)) == 4 and s.navs == [ls.SEARCH_URL]
    ls.finish(s, 20);assert ls.continuable(s) == 'case1'   # 已经没有更窄的条件：别每批都重搜


async def test_wide_result_is_kept_when_replanning_fails_12_23(monkeypatch):
    calls = []
    async def plan_search(manager, case, history, *, llm=None):
        calls.append(1)
        if len(calls) > 1:raise ls.ScreeningUnavailable('模型定搜索条件暂不可用')
        return COND
    monkeypatch.setattr(ls, 'plan_search', plan_search)
    s = Session(totals=(3000,))
    assert len(await ls.open_list(s, CASE)) == 4 and s.navs == [ls.SEARCH_URL]


def test_retry_room_covers_the_search_and_the_usual_reserve_12_23():
    from cloakup import autopilot
    assert ls.RESEARCH_ACTION_NEED == 20 + autopilot.ACTION_HEADROOM + autopilot.OUTREACH_INBOX_RESERVE
```

改现有测试：
- `test_too_many_results_are_read_without_a_second_search_12_04` 删除，规则已被取代。它对审计 `applied`、`not_applied` 的核对移到上面第一个测试。
- `test_open_list_retries_once_when_results_are_empty`：期望的历史条目加 `'level': 0`。

- [ ] **Step 2: 确认失败**：`.venv/bin/python -m pytest tests/test_liepin_search.py -q`

- [ ] **Step 3: 实现 `open_list`**，每次循环的顺序：
  1. 第 2 次进入时，先查整页跳转。上次是 0 人：不够照旧记 `retry_skipped_budget` 并结束。上次超过 500 人：依次查整页跳转、页面操作，不够记 `narrow_skipped` 并跳出，保留第一次的结果。
  2. `level = next_level(history)`，再定条件（第 1 次仍可 `reusable`）。收紧重搜时 `plan_search` 抛 `ScreeningUnavailable` → 记原因、跳出；0 人放宽时照旧抛出。
  3. 收紧重搜且条件与上一次相同 → `state['level'] = level`、记 `same`、跳出。0 人放宽不做这个比较。
  4. 搜索，写 `state`（含 `level`）、日志、审计。
  5. `0 < total <= GOOD_MAX` 跳出；否则把本次（含 `level`）接到 `history`，继续循环。

  跳出后仍是 `total` 为 0 返回 `[]`，否则 `read_cards`。`next_level`、`GOOD_MAX`、`LEVEL_MAX` 从 `liepin_search_plan` 导入，`ScreeningUnavailable` 从 `screening` 导入。搜索中途的错误不拦，照旧抛出。
  `_why_not` 在 `list_done` 之后加：`total > GOOD_MAX` 且 `state.get('level', LEVEL_MAX) < LEVEL_MAX` → `too_wide`，文档字符串同步。

- [ ] **Step 4: 确认通过**：`.venv/bin/python -m pytest tests/test_liepin_search.py tests/test_liepin_search_plan.py tests/test_autopilot.py -q`

- [ ] **Step 5: 提交**：`git commit -m "Search Liepin once more before reading a list of over 500 people"`

---

### Task 3: 管理员固定城市和公司

**Files:**
- Modify: `cloakup/liepin_search_plan.py`（`PRESET_FIELDS`、`checked_preset`）、`cloakup/web/agents.js:155-190`（`spSummary`、表单、保存）
- Test: `tests/test_liepin_search_plan.py`、`tests/test_job_changes.py`、`tests/test_web_platform.py`

**Interfaces:**
- Produces: `search_preset.fixed` 可含 `city: str` 和 `companies: {'scope': 'all'|'current'|'past', 'words': [str]}`；`PRESET_FIELDS = ('years', 'education', 'city', 'titles', 'companies', 'keywords', 'active')`

- [ ] **Step 1: 写失败测试**

```python
def test_preset_city_is_one_plain_name_12_23():
    city = lambda v: sp.checked_preset({'fixed': {'city': v}, 'note': ''})['fixed']
    assert city(' 武汉市 ') == city('武汉') == {'city': '武汉'}
    for bad in ('武汉、长沙', '武汉,长沙', '武汉 长沙', '武汉/长沙'):
        with pytest.raises(ValueError, match='城市只能填一个'):city(bad)
    with pytest.raises(ValueError):city(3)
    assert city('') == {} and city(None) == {}


async def test_fixed_city_and_companies_override_the_model_12_23():
    fixed = {'city': '武汉', 'companies': {'scope': 'past', 'words': ['示例公司']}}
    case = job_case();case['job_sourcing']['search_preset'] = sp.checked_preset({'fixed': fixed, 'note': ''})
    out = await sp.plan_search(NS(cases=Cases()), case, [], llm=FakeLLM({**GOOD, 'city': None}))
    assert out['city'] == '武汉' and out['companies'] == fixed['companies']
```

  - `test_checked_preset_accepts_only_page_fields_and_short_note`：字段集合加 `city`、`companies`。
  - `test_job_changes.py` 的 `test_search_preset_change_…_12_04`：`preset['fixed']` 加 `'city': '武汉'`，其余断言不变。
  - `test_web_platform.py` 新增 `test_search_preset_form_has_city_and_companies_12_23`，用文件里现有的 `run_js`（需要时一并载入 `agents.js`）。断言：
    - `spSummary({city:'武汉',companies:{scope:'past',words:['甲','乙']}})` 等于 `['城市：武汉','公司名称（曾任）：甲、乙']`；
    - 编辑表单含 `name="city"`、`name="companies_scope"`、`name="companies_words"`，已存的值回填；
    - 提交后 `POST` 内容的 `fixed` 含这两项，留空时不含。

- [ ] **Step 2: 确认失败**：`.venv/bin/python -m pytest tests/test_liepin_search_plan.py tests/test_job_changes.py tests/test_web_platform.py -q`

- [ ] **Step 3: 实现**
  - 城市先去首尾空白，空的当作不固定；含 `、，,/` 或空白报“城市只能填一个”；超过 2 个字且以“市”结尾的去掉“市”。
  - 错误提示改为“固定条件只能是工作年限、学历、城市、职位名称、公司名称、关键词、活跃度”。
  - 表单照职位名称一组的写法：公司最多 5 个、每个 20 字，前端校验同时覆盖公司。`spSummary` 顺序为工龄、学历、城市、职位名称、公司名称、关键词、活跃度。
  - 城市框标签：“城市（只填一个，留空不固定）”。旁边的说明：“要与猎聘找人页直接列出的城市一致；列表里没有时系统不搜索，当天满 3 次会生成待办。”

- [ ] **Step 4: 确认通过**：同 Step 2 命令。

- [ ] **Step 5: 提交**：`git commit -m "Let the admin fix the Liepin search city and companies"`

---

### Task 4: 从页面读回条件选项

**Files:**
- Modify: `cloakup/liepin_selectors.py`、`cloakup/liepin_search.py`、`cloakup/browser_errands.py`、`cloakup/workbench.py`（接口与状态）、`cloakup/web/agents.js`、`cloakup/web/platform.js:295-296`（代办名称与列表）
- Test: `tests/test_liepin_search.py`、`tests/test_browser_errands.py`、`tests/test_web_platform.py`

**Interfaces:**
- Produces:
  - 定位：`search.school`（`.search-filter .sfilter-additional`）、`search.enrollment`（`.sfilter-edu .edu-tz-select`，可点）、`search.enrollment_value`（其 `.ant-select-selection-item`）
  - `liepin_search.read_options(session) -> dict[str, list[str]]`，键取自 `OPTION_FIELDS = ('city', 'expected_city', 'enrollment', 'school', 'active', 'job_hop')`；读不到的键不出现
  - `liepin_search_plan.options(db) -> dict`：读文档 `('liepin_search_options', 'liepin')`，形如 `{'at': float, 'fields': {...}, 'missing': [...]}`；没有返回 `{}`
  - 代办 `kind='search_options'`，`browser_errands.request_search_options(manager, body) -> dict`；接口 `POST /api/platform-search-options`，body `{'platform': 'liepin'}`；工作台状态带 `liepin_search_options`

- [ ] **Step 1: 写失败测试**
  - `test_read_options_never_searches_or_picks_12_23`：用 `search.html` 夹具，`OPTIONS` 加统招下拉的选项；同类名的两个 `sfilter-other-select` 按行标题区分，活跃度和跳槽频率给不同选项。断言：六个键的文字与页面一致且不含“不限”；`navs` 只有 1 次；点击里没有“搜索”、没有任何选项、没有 `sexSelectStyle` 和 `age-box`；每个展开的下拉之后都有一次 `Escape`；结束后只剩沟通页标签页。
  - `test_read_options_keeps_going_when_one_dropdown_is_covered_12_23`：一个下拉被盖住时，结果少这个键，其余照读。
  - `test_search_options_errand_saves_and_keeps_missing_fields_12_23`（`test_browser_errands.py`，照 `test_jd_read_errand_for_an_already_bound_job` 的写法）：保存 `at`、`fields`、`missing`；第二次缺一项时该项保留旧值并进 `missing`；已有一条在排队时再登记抛 `ValueError('已有读取搜索条件选项的代办等待执行')`；`platform='boss'` 拒绝；登录失效照常按页面级问题停下。
  - 现有两处对 `READ_KINDS`、`MAINTENANCE_KINDS` 的断言加 `'search_options'`。

- [ ] **Step 2: 确认失败**：`.venv/bin/python -m pytest tests/test_liepin_search.py tests/test_browser_errands.py tests/test_web_platform.py -q`

- [ ] **Step 3: 实现**
  - `read_options`：`_room(session, SEARCH_NAV_NEED)` → `_goto(..., tab=True)` → `_settle_form` → `FORM_JS` 读一排选项（城市两行按顺序、院校），再逐个展开三个下拉读 `search.dropdown_option` 后按 Esc。`_Covered` 只跳过这一项。结束（包括出错）用 `close_list` 收尾，页面级问题留给人看，照它现有的 `keep_problem` 规则。
  - 代办归入 `READ_KINDS`（因此也是维护代办，时段外可做；冷静期、风险、休息、页面预算照旧拦），路由和派发照 `request_jd_read`，不需要岗位。
  - 岗位页“猎聘搜索条件”区加按钮“读取猎聘选项”，显示上次读取时间和没读到的项；排队时按钮停用。

- [ ] **Step 4: 确认通过**：同 Step 2 命令。
- [ ] **Step 5: 提交**：`git commit -m "Read the Liepin search options from the page"`

---

### Task 5: 设置并填写期望城市、统招、院校、活跃度、跳槽频率

**Files:**
- Modify: `cloakup/liepin_search_plan.py`、`cloakup/liepin_search.py`（`FORM_JS`、`MEMORY_JS`、`_fill_form`、`_fill_checked`、`_not_applied`）、`cloakup/job_changes.py:90-95`、`cloakup/web/agents.js`、`cloakup/web/sourcing.js:60`（演练条件文字）
- Test: `tests/test_liepin_search_plan.py`、`tests/test_liepin_search.py`、`tests/test_job_changes.py`、`tests/test_web_platform.py`

**Interfaces:**
- Consumes: `options(db)`（Task 4）、`PRESET_FIELDS`（Task 3）
- Produces:
  - `ADMIN_FIELDS = ('expected_city', 'enrollment', 'school', 'job_hop')`，都是选项文字；追加进 `PRESET_FIELDS`
  - `CONDITION_SCHEMA`：`SEARCH_SCHEMA` 加这四个可选字段；`checked` 用它。送模型的仍是 `SEARCH_SCHEMA`，模型给不出这四项，旧审计仍合格
  - `checked_preset(value, options=None) -> dict`：保存入口传 `options(db)`；读取已存预设时不传，只查格式

- [ ] **Step 1: 写失败测试**

```python
OPTS = {'at': 1.0, 'fields': {'city': ['武汉'], 'expected_city': ['武汉'], 'enrollment': ['选项甲'], 'active': ['选项乙'], 'job_hop': ['选项丙']}, 'missing': ['school']}


def test_admin_fields_must_be_page_options_12_23():
    ok = {'expected_city': '武汉', 'enrollment': '选项甲', 'active': '选项乙', 'job_hop': '选项丙'}
    assert sp.checked_preset({'fixed': ok, 'note': ''}, OPTS)['fixed'] == ok
    for bad in ({'enrollment': '没有这项'}, {'active': '活跃'}, {'city': '宁德'}):
        with pytest.raises(ValueError, match='不在猎聘的选项里'):sp.checked_preset({'fixed': bad, 'note': ''}, OPTS)
    for options in ({}, OPTS):
        with pytest.raises(ValueError, match='请先读取猎聘选项'):sp.checked_preset({'fixed': {'school': '选项丁'}, 'note': ''}, options)
    assert sp.checked_preset({'fixed': {'city': '宁德'}, 'note': ''}, {})['fixed'] == {'city': '宁德'}   # 没读过选项：城市照旧可填


def test_reused_conditions_drop_unfixed_admin_fields_12_23():
    last = {'conditions': {**GOOD, 'expected_city': '武汉'}, 'total': 200, 'passed': 2, 'reviewed': 3}
    assert sp.reusable({'job_sourcing': {}}, [last]) == GOOD
    fixed = {'job_sourcing': {'search_preset': {'fixed': {'expected_city': '武汉'}, 'note': ''}}}
    assert sp.reusable(fixed, [last]) == {**GOOD, 'expected_city': '武汉'}
```

  - `test_model_activity_outside_the_page_options_is_dropped_12_23`：`manager.db` 有 `OPTS` 时载荷带 `active_options == ['选项乙']`；模型给“活跃”则结果 `active is None`，给“选项乙”保留；没有选项时载荷不带这个键、行为不变。
  - `test_admin_conditions_are_filled_on_the_page_12_23`（`test_liepin_search.py`）：四项都选上；期望城市点的是第二行城市；下拉按行标题点对；审计 `applied` 含四项、`not_applied` 不含。
  - `test_expected_city_that_cannot_be_picked_never_searches_12_23`：照 `..._issue75_12_22` 两个城市测试，期望城市没选上就不点“搜索”，错误写明是期望城市。
  - `test_missing_school_option_is_recorded_and_the_search_goes_on_12_23`：`skipped` 与 `not_applied` 含 `school`，照常读卡片。
  - `test_job_changes.py`：没读过选项时设院校被拒绝；存入 `OPTS` 后设统招成功并在安全点生效。
  - `test_web_platform.py`：有选项时五项是下拉、旧的活跃度文字框不再出现；没有选项时五项停用并提示先读取；已存但不在选项里的旧活跃度显示为“（猎聘上没有这一项，请重选）”。

- [ ] **Step 2: 确认失败**：`.venv/bin/python -m pytest tests/test_liepin_search_plan.py tests/test_liepin_search.py tests/test_job_changes.py tests/test_web_platform.py -q`

- [ ] **Step 3: 实现**
  - `FORM_JS`、`MEMORY_JS` 现在把两行城市混在一起或只读第一行：`city` 只取第一行，另加 `expected_city`、`school`、`enrollment`、`job_hop`。活跃度、跳槽频率按行标题取，不按顺序。
  - `_fill_form` 复用现有点选项和 `_choose` 的写法，每项包在 `guarded` 里。`_fill_checked` 把目前城市的核对和重填同样用于期望城市。
  - 界面名称依次为：期望城市、统招要求、院校要求、活跃度、跳槽频率。
  - `search_run` 审计已有 `not_applied`，岗位页“最近几次实际条件”把它显示为“没生效：…”（`recent_searches` 带出这个字段）。

- [ ] **Step 4: 确认通过**：同 Step 2 命令。
- [ ] **Step 5: 提交**：`git commit -m "Let the admin set the remaining Liepin search conditions"`

---

### Task 6: 采集行业、当前职位、其他城市的弹层

**Files:**
- Modify: `cloakup/liepin_probe.py`（`SKELETON_JS`、`_clean`）
- Test: `tests/test_liepin_probe.py`

**Interfaces:**
- Produces: 找人页的骨架节点在条件区和弹层内多 `option: str`（最多 20 字）；其他页面和结果列表不变

- [ ] **Step 1: 写失败测试** `test_search_page_capture_keeps_option_texts_but_no_people_12_23`：找人页夹具插入一个打开的 `.ant-modal` 和一个 `.antd-lp-city`，各含选项文字。断言：选项文字在 `option` 里；结果列表里的姓名、公司、年龄都不在输出；年龄、性别区域没有 `option`；同样的弹层放在沟通页时不留文字。
- [ ] **Step 2: 确认失败**：`.venv/bin/python -m pytest tests/test_liepin_probe.py -q`
- [ ] **Step 3: 实现**：只在路径为找人页时，对 `.search-filter`、`.ant-modal`、`.ant-popover`、`.ant-select-dropdown`、`.antd-lp-city` 内的节点留自身文字；在 `.result-list`、`.age-box`、`.sexSelectStyle` 内一律不留。Python 侧 `_clean` 再按路径和长度挡一次。
- [ ] **Step 4: 确认通过**：同 Step 2 命令。
- [ ] **Step 5: 提交**：`git commit -m "Keep option texts when capturing the Liepin search form"`

采集要管理员在猎聘那台机器上做：暂停猎聘任务，在找人页依次手动展开“当前行业”“当前职位”“其他城市”，每展开一个调用一次 `POST /api/platform-probe`。拿到三份结构后另写计划接入，本计划不填这三项。

---

### Task 7: 文档与整体核对

**Files:**
- Modify: `CLAUDE.md`、`docs/robot-behaviour-measures.md:71`、`docs/workbench-map.md:33`

- [ ] **Step 1: 改文档**
  - `CLAUDE.md`“找人收窄”一条：换成档位规则、超过 500 人当批重搜一次、50 次页面操作的门槛、四种不重搜的原因，注明 2026-12-23 管理员确认并取代 12-04 的“每批最多搜一次”。
  - `CLAUDE.md`“猎聘页面操作少花在没结果的事上”一条：不接着看的原因加 `too_wide`。
  - `docs/robot-behaviour-measures.md`：第 71 行更新做法，写明重搜一次约 19 次页面操作。
  - `docs/workbench-map.md`：固定条件列全，写明“读取猎聘选项”按钮和代办 `search_options`。
  - `CLAUDE.md` 约束 7：猎聘“定搜索条件”另送绑定职位的工作地点和活跃度选项文字；岗位维护代办清单加“读搜索条件选项”。

- [ ] **Step 2: 全量核对**：`.venv/bin/python -m pytest tests -q` 全部通过；`.venv/bin/ruff check .` 无报错；`grep -rn "LADDER\|LOOSEN\|ACTIVE_RECENT" cloakup tests` 无结果。

- [ ] **Step 3: 提交**：`git commit -m "Document the narrower Liepin search rules"`

---

## 上线（代码合入后，由管理员决定时间，不属于上面的任务）

1. 在猎聘那台机器上更新代码；更新会中断任务，猎聘版本需重新验收发布，由系统自动进行。
2. 点“读取猎聘选项”，核对选项文字，再设固定条件。首批首聊前，在岗位页点“演练一批”，核对实际条件和结果数。演练不发消息。
3. 看两天 `liepin_search` 日志：每批最后一次搜索的 `total` 是否在 500 以内、`narrow_skipped` 的原因、当天页面操作何时用完。日报的“结果人数中位”会把重搜前的那次也算进去，偏高，不能单独作依据。
