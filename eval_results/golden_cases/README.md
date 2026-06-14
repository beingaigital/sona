## Golden cases

本目录用于沉淀**可复现/可回归**的“高质量范本运行”产物，供后续：

- 回归测试：确保改动不会显著破坏报告质量与关键 guard 指标
- 报告模板参考：沉淀优秀结构/图表配置/叙事风格
- Harness 评分对照：以 `runtime_harness_scorecard.json` 为基线

约定（v1）：

- 每个案例一个子目录：`eval_results/golden_cases/<case_id>/`
- 必选文件：
  - `manifest.json`
  - `runtime_harness_scorecard.json`
  - `runtime_harness_trace.json`（若存在）
- 推荐文件：
  - `report.html`
  - `report_meta.json`
  - `process_*.json`（挑选轻量过程文件，避免提交大 CSV）

已沉淀案例：

- `event_analysis_12306_14cars_20260426`：铁路服务/亲子购票争议。
- `event_analysis_changlong_panda_health_20260514`：文旅动物健康舆情。
- `event_analysis_disney_smoking_20260427`：公共场所控烟争议。
- `event_analysis_goose_leg_aunt_duck_leg_20260613`：“鹅腿阿姨”以鸭腿冒充鹅腿争议，包含微博智搜/人工摘要吸收、过程痕迹清除、时间线同步修订与分主体处置建议基线。
- `event_analysis_regular_train_smoking_ban_20260527`：普速列车全面禁烟议题，包含人工参考资料改写、图表脚本修复与微博智搜失败 warning 基线。
