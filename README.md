# yangyang-community-language-newsletter-balance

社区多语公告的分语种可读稿进入服务后，由少数语言简报多样性重排流程输出保留语言覆盖及紧急时限的简报编排。 业务对象、数据边界和运维流程见[业务说明](DOMAIN.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/demo.sqlite3 snapshot state/demo-backup.sqlite3
python3 -m service inspect-snapshot state/demo-backup.sqlite3
python3 -m service --db state/live.sqlite3 serve
```

使用 Python 3.11.2。已有 pytest 的环境也可以运行 `pytest -q`。`demo` 读取 `fixtures/demo.json` 并校验每一步的响应。首次演示使用新的 SQLite 路径，下一次完整演示可换一个路径。每个业务动作都是 CLI 子命令，可用 `--input` 接收 JSON 文件或标准输入。`snapshot` 如遇同名目标会返回结构化冲突，`inspect-snapshot --sha256` 可核对预期摘要。

## 容器运行

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
curl -fsS http://127.0.0.1:19809/health
docker compose down
```

Compose 默认绑定本机端口 19809，可用 `API_PORT` 覆盖。`SEARCH_DB` 指定本地 SQLite 路径，容器默认使用 `/data/service.sqlite3`。`docker compose down` 保留命名卷。容器内 CLI 和 HTTP 共享该卷。新库演示前可用 `docker compose exec api python3 -m service --db /data/second-demo.sqlite3 demo` 显式选择另一份数据库。

## 目录结构

```text
service/             业务服务包
  __main__.py       运行 python3 -m service 的入口
  cli.py            argparse 子命令及 JSON 输入
  application.py    事务分发、重试回执和审计记录
  http_api.py       ThreadingHTTPServer 接口与错误响应
  storage.py        建表、SQLite WAL 和事务管理
  maintenance.py   SQLite 快照与摘要校验命令
  snapshot.py      复制已提交状态并原子发布备份文件
  snapshot_report.py  备份完整性、摘要与表行数
  domain/           持久化业务状态、约束和计算
    feeds.py           Compile source rows into immutable releases and activate them conditionally.
    handoffs.py        Turn one live recommendation into a reviewed handoff, booking its claim atomically.
    language_balance.py Balance language coverage, deadlines and available reading space for the next issue.
    calibration.py     Scale-invariant coverage gaps from recent counts plus current opportunities, the carry-promise queue and frozen calibration records.
    operations.py      Track source-independent live facts, including timestamped corrections and removals.
    planning.py        Save recommendations along with the evidence and usage claims each proposes.
    workflow.py        Bind the online feed, facts, planning and review operations.
tests/               领域规则、持久化、HTTP 与 CLI 的回归测试
fixtures/            演示步骤及可复用业务示例输入
docs/                API、运维与业务操作步骤
examples/            可执行的 HTTP 请求样例
Dockerfile           Python 3.11.2 slim 镜像构建
compose.yaml         本机 API 服务、健康检查和 SQLite 命名卷
requirements.txt     依赖清单
pyproject.toml       Python 版本及项目元数据
Makefile             test、demo 和 run 快捷命令
```

## 历史覆盖校准

`balance-newsletter-editions` 的排序依据由 `service/domain/calibration.py` 统一计算，并随计划冻结保存（计划响应的 `calibration` 字段、`business_plans.calibration` 与 `coverage_calibrations` 表）：

- 校准缺口使用归一化比例（近期已刊份额对比当期可刊机会份额），历史样本同比例放大任意倍数都不会改变顺序；整份精确有理比值与定点权重一并留痕。
- 某语种当期没有任何可刊稿（未审、撤稿、过期或超字数）时，不进入缺口与首选约束，只在 `excluded_languages` 中说明。
- 当期缺口最大的语种必须出现在首选结果中（只要存在覆盖全部必需主题的可行编排）。
- 往期承诺（`coverage_promises`）按“最早未兑现优先、再比缺口、再比语种声明顺序”由服务裁决；签发布局实际覆盖的语种承诺自动兑现，取消签发则重新挂起。
- 同一 `plan_id` 重试直接返回已保存计划，不重算校准样本；签发、取消、完结都不会删除校准记录。
- `inspect-coverage-calibration`（别名 `calibration-history`）可按 `plan_id`/`issue` 回看原始依据，或列出最近至多 100 期记录并返回 O(n) 汇总。

## 操作资料

- [HTTP 接口](docs/API.md)与[HTTP 示例请求](examples/actions.http)
- [端到端演示](docs/SCENARIO.md)
- [备份与恢复](docs/OPERATIONS.md)
