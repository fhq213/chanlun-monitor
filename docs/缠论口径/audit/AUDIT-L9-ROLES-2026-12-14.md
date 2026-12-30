# 审计 · 第 9 层：段角色时间线（2026-12-14）

涉及：`segment_zs._role_map_of` / `audit_segment_roles` / `chartapi.serialize.serialize_seg_roles`
样本：BTCUSDT 4h/15m、ETHUSDT 15m、ZECUSDT 15m、XRPUSDT 1m。

---

## 一、角色定义与原文对应

| 角色 | 含义 | 原文依据 | 是否原文概念 |
|---|---|---|---|
| `enter` | 进入段 a | a+A+b+B+c 的 a | ✅ |
| `body` | 本体三段 | 17 课「至少三个连续次级别走势类型所重叠」 | ✅ |
| `extension` | 延伸段 | 20 课定理一「延伸 ⟺ 与 [ZD,ZG] 有重叠」 | ✅ |
| `leave` | 离开段 c | a+A+b+B+c 的 c | ✅ |
| `leave_connection` | 连接段集合（A.leave…B.enter） | 原文 c 兼 B 的 a | ✅ |
| `open` / `pending` / `leave_candidate` | 状态机中间态 | — | ❌ **实现内部** |

---

## 二、实测（5 个数据集）

| 数据 | 段 | 中枢 | 成员未声明 | unassigned 段 |
|---|---|---|---|---|
| BTCUSDT 4h | 55 | 7 | **0** | 7（13%） |
| BTCUSDT 15m | 49 | 6 | **0** | 4（8%） |
| ETHUSDT 15m | 60 | 7 | **0** | 2（3%） |
| ZECUSDT 15m | 62 | 4 | **0** | 10（16%） |
| XRPUSDT 1m | 40 | 2 | **0** | 4（10%） |

### 一致性检查
- ✅ **每个中枢成员段都有角色**（成员未声明 = 0）
- ✅ **body ∩ extension = 0**（本体与延伸互斥）
- ✅ **多角色组合全部可解释**：
  - `(enter, leave, leave_connection)` / `(leave, leave_connection)` /
    `(enter, leave_connection)` —— 都是原文「**前中枢的离开段 = 后中枢的进入段**」的体现
  - `(pending, open)` —— 状态机中间态，同一段既悬置又待结算
- ✅ `unassigned` 段 = **不属于任何中枢**的段（连接段 / 未成枢段），
  作为解释性输出存在，不会"凭空消失"（3%~16%，与未被中枢覆盖的段比例吻合）

---

## 三、角色字段是否参与判定

**大部分是只读**（`segRoles` 前端不渲染，纯 API 观测字段），但 `body_indices` 参与两处**守门**：

| 位置 | 用途 | 口径 |
|---|---|---|
| `chanlun_engine.py:2877` | 「当前段必须是中枢之后的 n」守门（防同一中枢震荡里的次高/次低误判） | 用 `body_last`（**本体末段**） |
| `chanlun_engine.py:2996` | 「分型必须出现在离开段终点之后」守门 | 用 `body_last` |
| `segment_points.third_point` | **真正的三买定义** | 用 `body_end_of(zs)`（**本体+延伸末段**）✅ 与 20 课一致 |

代码注释明确解释：守门不能用 `body_end_of`（含延伸段会把合法的 n 拒掉）—— 守门与定义**刻意分开**，定义仍按原文口径。

---

## 四、结论

**段角色时间线是自洽的，且与原文结构对应。**

| 判据 | 结果 |
|---|---|
| 角色 ↔ 原文映射 | ✅ enter/body/extension/leave 分别对应 a/本体/延伸/c |
| 成员完整性（无段丢失） | ✅ 0 未声明 |
| 互斥性（body ∩ extension） | ✅ 0 冲突 |
| 多角色是否可解释 | ✅ 全部对应「离开段兼任进入段」 |
| 未归属段是否透明 | ✅ 标 `unassigned`，不静默丢弃 |
| 是否影响判定 | 只读为主；`body_indices` 仅用于两处守门，定义口径正确 |

### 需要注记（非缺陷）
| 项 | 说明 |
|---|---|
| `open` / `pending` / `leave_candidate` | **实现内部状态**，不是原文概念；建议在文档/接口里显式标注「内部状态」 |
| `segRoles` 前端不渲染 | 纯调试字段，不影响图表 |
| unassigned 段 | 属正常（连接段/未成枢段），不是缺陷 |

---

## 五、可选的改进建议（不需用户拍板，仅记录）

1. 角色枚举里把 `open/pending/leave_candidate` 单独归为「内部状态」组，
   与原文四角色（enter/body/extension/leave）在接口上分开，避免以后被误当原文概念用。
2. `audit_segment_roles` 可顺带输出「该段所属中枢」的标识，便于排查时定位。
