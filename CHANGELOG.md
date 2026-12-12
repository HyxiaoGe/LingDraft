# 更新日志

灵稿每次上线的改动，最新的在最上面。没有版本号，按上线日期记，每条后面是对应的 PR。

从 2026-11-13 这一批开始记；更早的改动见[合并过的 PR](https://github.com/HyxiaoGe/LingDraft/pulls?q=is%3Apr+is%3Amerged)。

## 2026.12.12

### 新增

- **「海报设计」技能与 HTML 对话图片预览，退役旧海报页面。** 工作任务里新增「海报设计」技能（无需沙箱即可使用）：带文案、优惠、日程的海报默认写成自适应比例的 HTML 版式在右栏实时预览和局部改稿，纯视觉画面直接走画图；右栏预览网页时支持用 `images/<图片编号>` 直接引用这段对话里用户发的图或 `generate_image` 画的配图。早先单独手写的 `#poster` 海报图、旧接口和 Playwright / SQLite 依赖一并下线。（[#180](https://github.com/HyxiaoGe/LingDraft/pull/180)）
- **「演示文稿」技能与版面视觉自检（`view_pages`）。** 能跑命令的工作任务里新增「演示文稿」技能（16:9 宽屏坐标、沙箱中文字体、结论式标题和版面密度规范），并新增 `view_pages` 工具：把沙箱里排出来的 PDF（或 PPT 经 LibreOffice 转出的 PDF）按页渲染成带边框的页面图交给看图模型检查压字、越界、缺字或对比度问题，发现版面瑕疵先改好脚本重出再交稿。（[#181](https://github.com/HyxiaoGe/LingDraft/pull/181)）

### 工程

- 清理 `models.toml` 里已用完免费额度的 7 个 TokenHub 接入点（`kimi-k3` 与 6 个 DeepSeek 接入点），避免无库跑评测时逐个撞完 402 再回退直连。（[#182](https://github.com/HyxiaoGe/LingDraft/pull/182)）
- `models.toml` 补上 2027 年国务院法定节假日安排（`holidays_through` 更新到 `2027-12-31`），DeepSeek 峰谷计费跨年后照常识别节假日闲时价。（[#181](https://github.com/HyxiaoGe/LingDraft/pull/181)）

## 2026.12.05

### 新增

- **语音输入。** 输入框旁边加麦克风，说完整段话经豆包流式语音识别 2.0 转成文字放进输入框，游客也能用；一次最长约 60 秒，音频不入库。（[#174](https://github.com/HyxiaoGe/LingDraft/pull/174)）
- **语音朗读与缓存。** 登录用户的回答下面加“朗读”，自动跳过代码块、表格和公式，按句子切段经豆包语音合成 2.0 念出来（[#175](https://github.com/HyxiaoGe/LingDraft/pull/175)）；念过的段存在服务器数据卷里，同样的字和音色再念不再找豆包计费，页面里再加一层内存缓存（[#177](https://github.com/HyxiaoGe/LingDraft/pull/177)）。

### 工程

- **数据库迁移。** 以前散在八个文件里的建表语句收拢成带版本号的 SQL 基线 `0001_baseline.sql`，起服务时按序执行并记在 `schema_migrations`（校验文件哈希，中间出错整批回滚）。（[#179](https://github.com/HyxiaoGe/LingDraft/pull/179)）
- **公开仓库补齐。** 根目录补上 MIT 许可证，整理 README 徽章、链接和外部引用。（[#178](https://github.com/HyxiaoGe/LingDraft/pull/178)）
- GitHub Actions 升到 Node 24 版本，去掉 Node 20 弃用警告。（[#176](https://github.com/HyxiaoGe/LingDraft/pull/176)）

## 2026.11.14

### 新增

- **技能。** 工作任务里，模型碰到对口的活会先读一份写好的做法再动手，过程里多一步“使用技能「数据可视化」”。第一批三个，都是分析数据用的：数据可视化（什么关系用什么图、怎么画得清楚不误导）、统计分析（描述统计、趋势、异常值、检验，哪些结论不能下）、分析核查（交出去之前查一遍算得对不对、结论站不站得住）。格式照 [Agent Skills](https://agentskills.io) 开放标准，三份说明来自 Anthropic 的 [knowledge-work-plugins](https://github.com/anthropics/knowledge-work-plugins)（Apache 2.0），按灵稿的沙箱改过。用不用由模型自己判断；要能跑命令才用得上，所以只在登录后的工作任务里有。（[#165](https://github.com/HyxiaoGe/LingDraft/pull/165)）

## 2026.11.13

### 新增

- **定时任务。** 让灵稿到点自己干活。在对话里说一句“每天早上 8 点给我一份 AI 新闻简报”就能建，也可以在新的定时任务页（左栏有入口）里填表单；每小时、每天、每周、只跑一次，或者用一句话说什么时候跑。每次的结果落在同一段对话里；到点跑的那一轮没人在场，不会停下来问。登录后可用，每人最多 5 个。（[#151](https://github.com/HyxiaoGe/LingDraft/pull/151)、[#152](https://github.com/HyxiaoGe/LingDraft/pull/152)）
- **定时任务跑完的提醒。** 页面右上角弹一条通知，左栏那段对话标上没看的条数；人不在页面时标签页的标题会提示，设置里开了通知的还会收到系统通知。（[#153](https://github.com/HyxiaoGe/LingDraft/pull/153)）
- 定时任务的对话在左栏用钟的图标。（[#154](https://github.com/HyxiaoGe/LingDraft/pull/154)）

### 性能

- **回答出字时不再整页重新渲染。** 以前每来一批字，左栏、输入框、轮次目录和以前的每一轮都跟着渲染一遍，对话越长越卡；现在只有正在答的那一轮跟着。19 轮的对话里同一句话各发一次，渲染合计从 2270 ms 降到 733 ms，单次超过 5 ms 的从 129 次降到 17 次（本机，React 开发版）。页面空着时也不再每 20 秒整页渲染一次。（[#160](https://github.com/HyxiaoGe/LingDraft/pull/160)）
- **右栏写长文档时不再越写越卡。** 内容每 80 ms 来一截，每截都要把整篇重新排一遍；现在篇幅长了按篇幅隔一会儿才跟上一次，1 万字以内和原来一样。写文档时主线程忙的占比：2 万字从 24% 降到 16%，3 万字从 33% 降到 15%。（[#160](https://github.com/HyxiaoGe/LingDraft/pull/160)）
- **再次打开页面不用重新下载。** 资源文件让浏览器一直缓存；不常变的库单独成文件，发新版时只有改过的那部分要重新下载。资料库、定时任务、设置、搜对话用到才取，一打开要下载的从 228 kB 降到 206 kB（gzip）。发版后旧页面取不到文件时，在那个位置提示刷新。（[#160](https://github.com/HyxiaoGe/LingDraft/pull/160)）
- **左栏的对话列表不再随对话数变慢。** 取列表不再把每段对话的检查点读一遍，69 段对话从约 1.8 秒降到 45–75 毫秒（[#155](https://github.com/HyxiaoGe/LingDraft/pull/155)）；先取最近 50 段，滚到底再多取（[#156](https://github.com/HyxiaoGe/LingDraft/pull/156)）。
- **以前的检查点不留。** 每段对话只留最新的一个检查点，存储不再随轮数按平方增长：151 段真实对话从 927 个检查点、137 MB 降到 151 个、31 MB。（[#158](https://github.com/HyxiaoGe/LingDraft/pull/158)）

### 修复

- 右栏预览的网页用不了 localStorage：预览是隔离开的，页面一读存储浏览器就报错，记分数、存进度的小游戏和小工具在预览里要么提示存储不可用，要么按钮全都没反应。现在预览时给页面一份只在内存里的 localStorage / sessionStorage，页面照常能用；只在这次预览里有，关掉右栏或换一版就没了。隔离没有放开，下载、复制拿到的还是原样。（[#164](https://github.com/HyxiaoGe/LingDraft/pull/164)）
- 回答是一整份没加代码块标记的 HTML 时（比如要求“只输出源码、不要代码块标记”），页面把它当普通文字排，标签和代码挤成一大段、中间夹着几块“纯文本”；现在显示成一个 HTML 代码块，能折叠、复制、下载。（[#162](https://github.com/HyxiaoGe/LingDraft/pull/162)）
- 刷新页面时左栏一度只剩当前这段对话，看着像别的都没了；现在列表取回来之前只放占位。（[#154](https://github.com/HyxiaoGe/LingDraft/pull/154)）
- 点停止正好落在两步之间时，这一轮被当成答完，做完的搜索结果在下一轮丢掉；现在照常按停止收尾。（[#157](https://github.com/HyxiaoGe/LingDraft/pull/157)）
- 重试时工具已经做成、问题也重新问了出来，状态却一直是“没跑完”，问题卡答不了。（[#157](https://github.com/HyxiaoGe/LingDraft/pull/157)）
- 删掉对话以后，里面出错的轮重新算进了额度。（[#159](https://github.com/HyxiaoGe/LingDraft/pull/159)）
- 删对话删到一半出错，剩下的检查点和文件再也删不到；现在再删一次就能删干净。（[#159](https://github.com/HyxiaoGe/LingDraft/pull/159)）

### 工程

- 前端加了单元测试（Vitest，`npm test`）：出字时收拾半截 Markdown、给没加标记的整份 HTML 补围栏、引用编号、实时片段和存下来的对话怎么合、时间和额度的写法、报错的转写，72 条，CI 里跟检查、构建一起跑。页面上看不出变化。（[#163](https://github.com/HyxiaoGe/LingDraft/pull/163)）
