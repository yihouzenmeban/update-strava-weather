# Strava 官方 PUT /activities/{id} 接口实测文档

> 历史实测记录：2026-10-19 创建手动测试活动，逐字段 PUT 后通过 GET 或网页验证；测试活动已删除。下表中的“文档是否列出”指当时的公开文档，并非当前支持承诺。手动活动的距离、用时结果不能外推为所有 GPS 活动均可修改。

本页记录历史接口实测。当前脚本的写入字段见 [同步规则](../README.md#同步规则)，真实写入须处于用户授权范围。网页 session 与表单字段另见 [网页接口分析](web-activity-api.md)。

## 实测接受的字段

| 字段 | 文档是否列出 | 接受的值 | 说明 |
|---|---|---|---|
| `name` | 是 | 字符串 | 活动标题 |
| `description` | 是 | 字符串（支持换行） | 活动描述 |
| `commute` | 是 | `true` / `false` | 通勤标记 |
| `trainer` | 是 | `true` / `false` | 室内标记 |
| `hide_from_home` | 是 | `true` / `false` | 在首页静音 |
| `sport_type` | 是 | 有效运动类型（如 `Run`、`Ride`、`TrailRun`） | 非法值返回 400 `{"message":"Bad Request","errors":[]}` |
| `type` | 是（已废弃） | 有效运动类型 | 实测接受（`Run`→`Ride` 生效，`sport_type` 联动变化） |
| `gear_id` | 是 | 装备 ID | 用假 ID 测试无变化；需真实装备 ID，未完全验证 |
| `elapsed_time` | 否 | 整数（秒） | **文档未列出但实测接受**（手动活动 600→900 生效） |
| `distance` | 否 | 数字（米） | **文档未列出但实测接受**（手动活动 0→5000 生效） |
| `selected_polyline_style` | **否** | 15 个值（见下表） | **文档未列出但实测接受**，HTTP 200；GET/PUT 返回中均不回显该字段，当前值只能去网页编辑页看 |
| `private_note` | **否** | 字符串 | **文档未列出但实测接受**，仅自己可见的备注；PUT 后 GET 可查到 |
| `visibility` | 是（2026-11-10 更新后） | `everyone` / `followers_only` / `only_me` | 2026-10-19 实测无变化；2026-11-10 API 更新后接受，只能往更私密改（改回公开需网页/App 手动）；2026-12-05 在测试活动上实测 PUT 生效（独立 GET 验证 `visibility=only_me`、`private=true`） |

### selected_polyline_style 可选值

| value | 网页显示名 |
|---|---|
| `activity_shorts` | 活动回放 |
| `default` | 标准 |
| `fatmap_satellite_3d` | 3D |
| `winter_3d` | 冬季 3D |
| `surface_type` | 泥土 |
| `elevation` | 海拔 |
| `gradient` | 坡度 |
| `heartrate` | 心率 |
| `pace` | 配速 |
| `power` | 功率 |
| `speed` | 速度 |
| `temperature` | 温度 |
| `time` | 时间 |
| `heatmap` | 活动热力 |
| `metro` | Strava Metro |

## 实测不接受的字段（PUT 后 GET 无变化）

| 字段 | 测试值 | 结果 |
|---|---|---|
| `private` | `true` | 无变化（仍为 `false`） |
| `perceived_exertion` | `7` / `activity[perceived_exertion]=8` | 无变化（仍为 `null`） |
| `prefer_perceived_exertion` | `true` | 无变化（仍为 `null`） |
| `start_date_local` | `2026-10-18T10:00:00` | 无变化（开始时间不可改） |
| `stats_visibility` | `stats_visibility[pace]=only_me` | PUT 返回 `{"message":"error"}`，值无变化 |

其余 GET 字段（`id`、`athlete`、`map`、`laps`、各类计数器、平均/最大配速心率等）
未逐个测试，不能仅凭 GET 返回就推断可写。

> 注意：未知字段不会报错，Strava 静默忽略。HTTP 200 不代表字段生效，
> 必须用独立的读路径（GET 或网页）验证。

## 读写不对称

- `selected_polyline_style`：当时 PUT 200 且网页确认生效，
  但该次 GET 和 PUT 响应均不回显。
  想知道当前值只能去网页编辑页看下拉框。
- `private_note`：写得进去，GET 也能查到，是例外。

## 示例

在仓库根目录执行前，先将 `ACTIVITY_ID` 设为明确获准修改的活动 ID 并导出。下面的示例直接写入坡度地图样式。共享请求函数会按需刷新令牌并记录用量。写入后请在网页确认地图样式。

```bash
python3 - <<'PY'
import os
from strava_api import activity_id_str, put_activity

activity_id = os.environ["ACTIVITY_ID"]
response = put_activity(activity_id, {"selected_polyline_style": "gradient"})
if activity_id_str(response) != activity_id:
    raise SystemExit("写入响应的活动 ID 与请求不一致")
PY
```
