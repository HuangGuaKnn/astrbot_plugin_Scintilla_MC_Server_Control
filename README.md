# astrbot_plugin_Scintilla_MC_Server_Control · Minecraft Server 智控台

给 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 用的 Minecraft 服务器控制插件：通过 **RCON** 远程下发指令，并把能力注册成 LLM 工具，用自然语言就能发物品、踢人、广播、查状态；同机部署时还能读服务端日志，把玩家进出 / 聊天 / 死亡 / 成就 / 指令播报到群聊。

> 不修改服务端本身、不依赖模组：只在服务端 `server.properties` 里开一个 RCON 端口即可（Mojang 官方服务端就支持）。

> [!IMPORTANT]
> 本项目大量使用 AI 进行辅助开发，但本人承诺已人工批阅所有代码，并保证可用。

<p>
  <a href="https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/releases"><img alt="最新版本" src="https://img.shields.io/github/v/release/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control?label=release&amp;sort=semver&amp;include_prereleases"></a>
  <a href="https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/LICENSE"><img alt="许可证" src="https://img.shields.io/github/license/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control?label=license"></a>
  <img alt="Python" src="https://img.shields.io/badge/Python-3.12-3776ab?logo=python&amp;logoColor=white">
  <img alt="AstrBot 4.26.0 或更新版本" src="https://img.shields.io/badge/AstrBot-%E2%89%A5%204.26.0-1f6feb">
  <a href="https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/stargazers"><img alt="Stars" src="https://img.shields.io/github/stars/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control?color=yellow"></a>
</p>

> 版本徽章**含预发布**（`include_prereleases`）：`main` 分支当前领先于最新的正式版，
> 只显示正式版会让徽章与代码状态对不上。想装稳定版请到 Releases 里挑没有 `Pre-release` 标记的那个。

## 文档

| 页面 | 内容 |
|---|---|
| [界面效果](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/docs/gallery.md) | 七个页签 + 服务器子页 + 设置页各分组的实机截图（深浅两套主题） |
| [配置详解](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/docs/configure.md) | 全部 10 组、103 项配置逐项说明与默认值 |
| [使用指南](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/docs/usage.md) | 从开 RCON 到自然语言下任务的完整流程、两种部署形态对比 |
| [版本支持](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/docs/compatibility.md) | 各 Minecraft 版本的**实测支持矩阵**：逐版本结论、语法分水岭、未实测区与已知边界 |
| [常见问题](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/docs/faq.md) | 安装与使用中容易踩到的坑 |
| [路线图](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/docs/roadmap.md) | 接下来要做什么，以及**明确不做**什么（三档状态：已排期 / 探索中 / 明确不做） |

## 界面预览

[![概览页](https://cdn.jsdelivr.net/gh/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control@main/docs/images/overview-dark.png?v=20261215)](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/docs/gallery.md)

[![服务器页](https://cdn.jsdelivr.net/gh/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control@main/docs/images/server-dark.png?v=20261215)](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/docs/gallery.md)

> 更多界面（终端 / 知识库 / 工作流 / 提示词 / 设置页六个分组）见 [界面效果](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/docs/gallery.md)。

---

## 功能一览

| 能力 | 说明 |
|---|---|
| 自然语言指令 | 「给 Steve 发一把钻石剑」→ LLM 调 `mc_give_item`；「把天气设成雷雨」→ `mc_execute_command` |
| 物品 ID 词典 | 扫服务端 `mods/`（Forge / NeoForge / Fabric）各 mod 的 jar，生成精确 ID 词典，支持中英文模糊搜索。**Paper / Spigot 系没有 `mods/`**，此时退化为从服务端原生 jar 里读**原版**英文物品表 —— 原版物品只有英文名（中文搜不到），模组物品与配方仍需 `mods/`；**1.13 以下**改读 jar 里的 legacy `.lang` 加内置逐世代表（可搜英文名与家族名） |
| 服务器事件播报 | 玩家 进入/离开/聊天/死亡/成就/指令 六类事件推送到指定会话，可逐类开关 |
| 聊天桥接 | 游戏内聊天 ↔ 群聊双向转发（可加符号、区分大小写、留空则转发全部） |
| WebUI 服务器管理 | 监控自动刷新。管理员可踢出玩家、封禁、批量解封、管理白名单和查看操作审计。最近进服 IP 可从轮转日志补查。回环、内网和链路本地地址可封禁，界面会提示可能的连带影响 |
| WebUI 终端 | 管理员可执行 RCON 命令。风险警告在执行按钮下方完整换行，终端日志有 1、1.5、3 秒三档刷新间隔 |
| 多 Agent 工作流 | 复杂整合包任务走 `分类 → 模板判断 → 前瞻建库 → 实现 → 纠错` 流水线，工具 `mc_workflow` 一键路由 |
| 知识库 | 沉淀「物品 ID / NBT 写法 / 满配方案」等经验；按服务端指纹分预设，换服不串库。内置 BM25 检索（中文二元切分，按字序匹配、套话自动降权），旧版检索保留为可选；可选叠加两条增强通道 —— **语义向量**（换种说法也能查到，需 Embedding 模型）与 **重排序精排**（召回候选池再交给 Rerank 模型排一次，需 Rerank 模型），均默认关闭、缺模型时安静退化。装了多个模型时可在设置页**手动指定**用哪一个，留空则自动取第一个 |
| 外部平台指令组 | `mcs` 指令组：绑定 / 解绑 / 查询 / 喊话 / 状态 / 踢人 / 封禁 / 解封 |
| 权限策略 | 命令工具支持**白名单**（默认，非管理员完全禁用**口头命令工具**）/ **黑名单** 两种策略，危险命令始终仅管理员 |
| 可视化设置 | 原生配置页 + 插件 WebUI（十个分组、深浅两套主题、顶部吸顶保存条） |

---

## 支持的 Minecraft 版本

| 服务端版本 | 自动命令生成 | 物品数据写法 |
| --- | --- | --- |
| **< 1.7.10**（远古版本） | ⚠️ **不在支持范围**<br>（仅按 1.7.10 尽力回落） | **不在支持范围内**。远古版本语法与数据差异过大，插件仅按 1.7.10 预扁平化规则尽力尝试生成命令，但不承诺可用性，暂不做专项适配支持 |
| **1.7.10 ~ 1.12.2**<br>*(1.7.10 为支持下限)* | ✅ 支持（物品类 `give`） | 预扁平化：**家族名 + 数据值**，如 `give <你> wool 3 14`（3 个红色羊毛）。域内值硬校验、**域外值一律拒绝** —— 那种数据值服务端不报错、却会静默回落甚至崩客户端。已实测签收 `1.7.10` / `1.12.2`（41 族域内值总账 + 正反样例）；`1.8.9` / `1.9.4` 按同世代推断。仍被拒的是 `clear` / `item` / `replaceitem` 等**非 `give`** 物品命令（理由见下） |
| **1.13 ~ 1.20.4** | ✅ 支持 | NBT：`netherite_sword{Enchantments:[{id:"minecraft:sharpness",lvl:5}]}` |
| **1.20.5 ~ 1.21+** | ✅ 支持 | 物品组件：`netherite_sword[enchantments={levels:{"minecraft:sharpness":5}}]` |
| 版本未知 / 读不到 | ⛔ 拒绝带数据命令 | 请在插件设置页手填服务端版本（异地 RCON 模式探测必然失败，只能手填；留空也能保存，但这类请求会被拒） |

几点说明：

- **最低支持版本为 `1.7.10`（维护边界）**：`1.7.10` 是本插件支持的最低版本。低于 `1.7.10` 的远古服务端（如 1.7.2、1.6.4 等）由于历史语法与数据体系差异过大，**不在官方维护范围内**；遇到此类版本时插件会按 1.7.10 规则**尽力回落（Best-Effort）**尝试，但无法保证稳定性与可用性。
- **版本能力由代码判定**（`core/version_caps.py`），不交给 AI 猜：版本 → 语法世代 → 注入 Agent 的硬约束片段；
  运行期还会按服务端回包复核（语法错误单独成态，可安全重写；结果未知则熔断不重发）。
- **真机实测已覆盖 `1.7.10` ~ `1.21.11` 共 14 台服务端、12 个版本号**（原版 / Forge / NeoForge / Paper / Fabric 五种载体），逐台点火，做过正反样例对照或载体核验；
  逐版本结论、语法分水岭与「未实测区」清单见 **[版本支持](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/docs/compatibility.md)**。
- 1.13 以下的**简单命令**（`time` / `weather` / `say` / `list` / `gamemode` / `kill` / `tellraw` /
  `title` / `kick` / `ban` / `pardon` 等）仍可正常生成；**物品类 `give` 自 v0.24.0 起也可生成**
  （家族名 + 数据值，逐世代数据表随插件发布）。
- 仍被拦的是 `clear` / `item` / `replaceitem` 与 `execute` / `effect` / `difficulty` / `data` /
  `summon` / `setblock` 这类 —— 它们在旧世代的写法与现版不同，插件宁可不发，也不发一条必然失败的。
- 守门对**所有执行入口**生效（工具、工作流、指令入口一视同仁）；1.13 以下放行的是**生成器产出**的 `give`
  （「已验证通道」），手填的旧版 NBT / 数字物品 ID 写法仍不放行 —— 想手动发旧版命令请在游戏控制台执行，插件不代为生成。
- 1.13 以下的预扁平化能力档案（`legacy_preflatten`）**已落地**：`1.7.10` / `1.12.2` 两代真机签收，
  中间版本（1.8 ~ 1.12）按同世代推断、出现问题时点杀；**数字物品 ID 路线明确不做**
  （1.12.2 起服务端已不再把纯数字当物品解析）。逐版本结论见 [版本支持](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/docs/compatibility.md)。

## 路线图

接下来做什么、以及**明确不做什么**，见 [路线图](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/docs/roadmap.md)。

- **明确不做**：数字物品 ID 反查、同时对接多个 RCON 目标、向非管理员开放 WebUI 命令执行

> 不写日期：单人维护，按「版本顺序」而不是「时间」推进；已发布的内容见 [CHANGELOG](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/CHANGELOG.md)。

---

## 安装

v0.28.0 需要 **AstrBot 4.26.0 或更新版本**。正在使用较早版本的 AstrBot 时，请先升级 AstrBot 再安装插件。

### 方式一：AstrBot 应用市场（推荐）

在 AstrBot WebUI 打开「插件市场」，搜索 **Minecraft Server 智控台** 或插件 ID `astrbot_plugin_Scintilla_MC_Server_Control`，点一下即可装好；以后本插件发新版本，也能在同一处直接升级（不用手动替换文件）。

### 方式二：手动安装

把本目录放进 AstrBot 的插件目录即可：

```
<AstrBot>/data/plugins/astrbot_plugin_Scintilla_MC_Server_Control/
```

也可以到 [Releases](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/releases) 下载打包好的 zip，解压后把整个文件夹放进 `data/plugins/`。

可选依赖：`psutil`（只有 `mcs 状态` 的内存 / CPU / 运行时长需要，缺了会自动降级）。

---

## 配置

### 1. 服务端开 RCON

`server.properties`：

```properties
enable-rcon=true
rcon.port=25575
rcon.password=你的密码
```

改完重启服务端。若 AstrBot 与服务端**不同机**，把 RCON 端口做端口映射后打开插件设置里的「异地 RCON 模式」——此时插件只用 RCON，不读本地文件（见下文「两种部署形态」）。

### 2. 插件侧

在 WebUI「设置」页填写：

| 配置 | 说明 |
|---|---|
| `rcon_host` / `rcon_port` / `rcon_password` | RCON 连接信息 |
| `server_dir` | **服务端根目录**（整合包 / 插件服务端解压后的那一层）。保存时会做结构校验（`logs/`、`libraries/`、`server.properties`、`eula.txt` 等特征），不像服务端根目录会拒绝保存 |
| `admin_ids` | 管理员 ID 列表：拥有全部权限（含危险命令）。群聊里填 QQ 号，WebChat 里填昵称 |
| `notify_targets` / `chat_bridge_targets` | 播报 / 桥接目标会话，格式 `平台ID:消息类型:会话ID`，也支持 `私聊:123456789`、`群聊:987654321` 简写 |

`server_dir` 用不到的三种情况插件会自动降级并明确告知：**未填写**、**结构校验没过**、**异地 RCON 模式**。此时事件播报 / 物品词典 / 知识库 / 版本探测全部停用，只保留纯 RCON 能力（PC 上的 WebUI 会把这些区块磨砂蒙住并写明原因）。

## 权限策略（重要）

命令工具（执行指令 / 发物品 / 广播）受策略闸门保护：

* **白名单（默认）**：非管理员完全不能使用口头命令工具，但保留「mcs 喊话」这类插件本体功能。
* **黑名单**：所有人都能用，但危险命令（stop / op / ban / kick / whitelist 等）与权限等级 ≥ 3 的管理命令仍仅管理员可用。

喊话、状态、查询、绑定这类插件自带功能不受策略影响。策略可在 WebUI「设置 → 权限与安全」里切换。
被闸门拦住时，工具返回的是**终局结论**（插件会同时给出会话级闩锁，避免 AI 反复换参数硬试）。

---

## `mcs` 指令组

在 AstrBot 聊天平台里发（**不是在游戏里输入**，前缀跟随 AstrBot 唤醒词设置）：

```
mcs 绑定 <游戏名>      绑定自己 → 游戏名（之后工具可省略玩家名）
mcs 解绑 / mcs 查询
mcs 喊话 <内容>        带昵称转发到服务器
mcs 状态               mspt / tps / 在线人数 / 运行时长 / 内存 / CPU
mcs 踢人 <玩家> [理由]  （仅管理员）
mcs 封禁 / 解封 <玩家>  （仅管理员）
```

---

## 多 Agent 工作流

复杂任务（数值计算、满配枪械、模组物品、复杂 NBT、批量指令）请让 AI 调用 `mc_workflow`，由流水线统一处理：

```
分类 Agent → 模板判断 Agent → 前瞻建库 Agent → 实现 Agent → 纠错 Agent
```

五个角色的系统提示词可在 WebUI「提示词」页或原生配置「⑩ 多 Agent 提示词」里改，保存即生效。
简单任务不必走流水线：单条原版指令、查玩家、广播直接调对应单工具即可。

---

## 测试

`tests/` 下是回归用例（无 pytest 依赖，直接跑脚本，末尾打印 `全部通过 ✅`）：

```powershell
# 用 AstrBot 自带解释器（<AstrBot>/backend/python/python.exe），或设置 ASTRBOT_APP_DIR
python tests\test_permission_gate.py      # 权限闸门白/黑名单
python tests\test_tool_guard.py           # 「拦截即终局」护栏
python tests\test_remote_rcon_mode.py     # 服务端目录校验 + 异地模式降级
python tests\test_server_identity.py      # 服务端指纹（mods/ 与 plugins/）
python tests\test_fingerprint_notice.py   # 指纹不匹配弹窗轮次记账
python tests\test_kb_entry_edit.py        # 知识条目编辑 / 改名语义
python tests\test_kb_search_engine.py     # 检索引擎双轨制（BM25 / 旧版）
python tests\test_kb_semantic_search.py   # 语义增强检索（RRF 融合 / 相似度门槛）
python tests\test_kb_rerank.py            # 重排序精排（候选池 / 兜底 / 配置键贯通）
python tests\test_kb_model_pick.py       # 指定嵌入 / 重排序模型（三条挑选路径 / 失效回落 / 展示名）
python tests\test_settings_save_resync.py # 保存设置即重算指纹
python tests\ui_theme_check.py            # UI 实跑（Playwright + Edge，会截图）
python tests\make_docs_images.py          # 重拍 docs/ 文档配图（界面改动后跑）
```

UI 用例需要 `playwright`（`pip install playwright`），并会用到系统 Edge / Chromium；截图输出到 `tests/_shots/`（已在 `.gitignore` 里）。
`make_docs_images.py` 另需 `Pillow`，输出到 `docs/images/`（这一份要入库）。
路径一律由 `tests/_paths.py` 自动发现，不写死任何机器路径。

---

## 遇到问题？请反馈

> **本插件是个人维护的开源项目。** `1.7.10` ~ `1.21.11` 已在 14 台服务端上做过实测（逐版本结论见 [版本支持](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/docs/compatibility.md)），
> 但样本都是干净的测试服 —— **真实整合包里那些模组命令与物品 ID，仍然是最缺的第一手资料**。

### 先看这两条：它们**不是故障**

| 现象 | 说明 |
| --- | --- |
| **1.7.10 ~ 1.12.2** 服务端上，`give` 按「家族名 + 数据值」**自动生成**（域外数据值拒绝）；`clear` / `item` / `replaceitem` / `execute` / `effect` / `summon` / `setblock` 仍被**明确拒绝并说明原因** | ✅ **预期行为**。1.13 以下没有「扁平名」，物品一律「家族名 + 数据值」（`wool 3 14` = 红色羊毛）；数据值超出台表合法域时**必须拒绝** —— 那个值服务端不报错、却会静默回落甚至崩客户端。详见 [支持的 Minecraft 版本](#支持的-minecraft-版本) |
| **低于 1.7.10** 的远古服务端报错或不兼容 | ⚠️ **不在支持范围**。插件支持下限为 `1.7.10`。更早版本的命令语法与数据差异巨大，插件仅作尽力回落尝试，暂不提供专门适配与问题处理 |
| **版本未知**时，附魔 / NBT / 物品组件请求被拒绝 | ✅ **预期行为**。到 WebUI「设置」页手填 `server_version_override` —— 异地 RCON 模式探测必然失败，只能手填（留空也能保存，只是这类请求会被拒） |

### 真要反馈，请带上这几样

到 **[Issues](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/issues)** 开一条，附上：

1. **插件版本** —— AstrBot 插件管理页可见，如 `v0.23.2`；
2. **服务端版本 + 加载器** —— 如 `1.20.1 · Forge 47.4.23`、`1.12.2 · Forge`；
3. **你原话说了什么** + **插件最终执行或拒绝的命令原文**；
4. **报错原文或截图** —— 服务端控制台、AstrBot 日志都可以；
5. 整合包用户请带上**整合包名 + 关键模组** —— 模组命令与物品 ID 常常才是元凶。

> 💡 **提 Issue 前请确认**：服务端版本不低于 **`1.7.10`**。因精力有限，低于 1.7.10 的远古版本暂无法提供专门适配与排查。
>
> 特别欢迎 **`1.8 ~ 1.12` 中间版本**（目前按同世代推断、未逐台实测）与 **`1.7.10` 模组物品**
> 的实测反馈 —— 模组物品在 1.7.10 走 `modid:name` + 动态分配的数字 ID，插件目前按
> 「无证据 → 拒绝」处理；Paper / Fabric 载体已自测（见上方版本支持），但**装了 mod 的 Paper / Fabric 服**仍是空白。

---

## 常见问题

> 下面是高频问题速查；更完整的排查清单见 **[常见问题（完整版）](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/blob/main/docs/faq.md)**。

**Q：工具都说「物品词典不可用」？**
服务端目录没配好。到 WebUI「设置」页填 `server_dir` 并保存——保存即重算指纹与词典，不用重载插件。

**Q：换了服务端，知识库会自己切吗？**
不会。指纹变化时插件只在 WebUI 弹全屏提醒并高亮不匹配的预设，是否搬家由你确认（预设支持复制 / 移动 / 绑定到本服务端）。

**Q：AstrBot 和服务端不同机？**
打开「异地 RCON 模式」：只走 RCON，依赖本地文件的功能全部禁用并在界面上写明原因。

**Q：能控制基岩版 / 代理端吗？**
只走 RCON 的标准能力，凡是不经 RCON 的功能（日志播报、词典、指纹）都要求能读到服务端目录。

**Q：tacz 枪械满配这类复杂指令为什么不能稳定成功？**

> [!CAUTION]
> 受 AstrBot 与 Minecraft 服务端**端到端链路**的限制，目前过重的指令任务还不能保证一次成功——比如 tacz 枪械满配这类命令，可能无法稳定触发。
> 插件已用「多 Agent 工作流 + 失败自动纠错重试」尽量兜底，但不承诺 100% 成功率。
> 欢迎到 [Issues](https://github.com/HuangGuaKnn/astrbot_plugin_Scintilla_MC_Server_Control/issues) 提出建议与失败案例，帮助这个项目继续改进。

---

## 许可

MIT（见 `LICENSE`）。本项目与 Mojang / Microsoft 无关联；Minecraft 是 Mojang Studios 的商标。请遵守你所在服务器的规则与 EULA。
