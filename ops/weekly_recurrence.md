**安装与用法**
私库安装：将脚本与ledger.py放同目录并调整路径后运行：
`python3 ops/weekly_recurrence.py --day 2027-01-01 --root /path/to/reports-repo`
`--day`指定截止业务日(含当天近7日)。只读现有日报，不发送、不改数据、不读凭据。

**JSON输出与局限**
输出JSON数组，仅含`kind`(类别)、`days`(去重天数≥2)、`count`(总次数)，按days、count降序及kind升序，不含敏感字段。
反例：无上榜输出`[]`；未来日期日报与漏报不纳入统计。
