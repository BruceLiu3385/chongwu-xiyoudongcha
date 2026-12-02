---
name: 西柚选品工作台
description: 用于按亚马逊类目初筛商品并补查流量的目录式工作台
colors:
  canvas: "#F2F5F3"
  surface: "#FFFFFF"
  sidebar: "#142729"
  ink: "#192A26"
  muted: "#485C55"
  helper: "#51665E"
  border: "#D8E2DD"
  subtle: "#E9EFEC"
  batch-background: "#1C3834"
  traffic-background: "#FCF5F1"
  brand: "#A83D2B"
  brand-hover: "#8D3021"
  brand-tint: "#F9EBE6"
  success: "#285F4B"
  warning: "#795317"
typography:
  page-title:
    fontFamily: Segoe UI Variable
    fontSize: 34px
    fontWeight: 700
  mobile-page-title:
    fontFamily: Segoe UI Variable
    fontSize: 26px
    fontWeight: 700
  section-title:
    fontFamily: Segoe UI Variable
    fontSize: 17px
    fontWeight: 650
  body:
    fontFamily: Segoe UI Variable
    fontSize: 14px
  helper:
    fontFamily: Segoe UI Variable
    fontSize: 12px
  identifier:
    fontFamily: Cascadia Mono
    fontSize: 12px
rounded:
  panel: 16px
  control: 8px
components:
  button-primary:
    backgroundColor: "{colors.brand}"
    textColor: "{colors.surface}"
    rounded: "{rounded.control}"
  button-primary-hover:
    backgroundColor: "{colors.brand-hover}"
    textColor: "{colors.surface}"
  filter-field:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    height: 40px
  touch-control:
    height: 44px
  work-panel:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.panel}"
---

# 西柚选品工作台

## Overview

面向选品人员日常操作的目录式工作台。整体安静、清晰，能容纳较密集的商品数据。用深色导航建立方向感，在浅色工作区让当前类目、筛选条件和结果形成清楚的阅读顺序。

## Colors

- **深炭绿（#142729）** 用于全局导航。当前批次标题使用深绿（#1C3834）和浅色文字。
- **雾灰绿（#F2F5F3）** 是页面底色，**白色（#FFFFFF）** 是表单、表格和详情面板底色。
- **墨绿灰（#192A26）** 用于标题与主要文字。**石板灰（#485C55）** 用于次级文字，**灰绿（#51665E）** 用于帮助说明。
- **灰绿细线（#D8E2DD）** 分隔面板与表格行。浅雾绿（#E9EFEC）用于中性背景，淡陶色（#FCF5F1）用于近 30 天自然流量条件。
- **陶土红（#A83D2B）** 用于主操作与浅色区域的键盘焦点。悬停加深至 **#8D3021**。**陶土浅色（#F9EBE6）** 用于选中区域的浅底，也用于深色导航的键盘焦点。
- **松绿色（#285F4B）** 表示通过或完成。**茶褐色（#795317）** 表示等待或须留意的状态。状态同时带文字。

## Typography

界面采用 Segoe UI Variable，回退到 Segoe UI。中文依次使用 Microsoft YaHei UI、PingFang SC、Noto Sans SC，末尾用系统无衬线。页面标题桌面约 34px，窄屏约 26px。面板标题约 17px，正文 14px，帮助与状态文字 12px。ASIN 与代码使用 Cascadia Mono 或 Consolas，流量得分、占比、计数和 Credits 使用等宽数字对齐。

## Layout

- 桌面保留全局导航，批次列表用表格汇总进度，窄屏将每个批次呈现为卡片。进入批次详情后，工作区从上到下呈现批次与类目、筛选表单、运行状态和结果。
- 商品条件按网格排布，近 30 天自然流量得分占比单独成组。保存和初筛按钮放在表单底部。
- 运行记录、处理进度和初筛 Credits 放在结果顶部。历史记录的续跑提示紧邻结果，补查的等待与 Credits 放在补查区。
- 「加入结果集」与「补查勾选商品」各有明确的操作区。勾选状态、独立的补查项目和费用说明与相应按钮相邻。
- 窄屏将批次、表单和结果按任务顺序单列排列。导航收起，文本与按钮可换行。数据表使用自己的横向滚动区，页面本身保持无横向溢出。

## Elevation & Depth

以面板填色和 1px 边线区分层级。较高层级用于弹窗与浮层，其余区域保持低对比度，避免削弱结果和状态的可读性。

## Shapes

面板使用 16px 圆角，按钮与表单控件使用 8px 圆角。桌面表单字段约 40px 高，窄屏主要操作按钮和字段至少 44px。

## Motion & Micro-interaction

悬停、按下和键盘焦点采用短促、稳定的反馈。等待和轮询期间保留内容位置，倒计时就地更新。遵循系统减少动态效果设置。

## Voice & Content Strategy

界面使用简明中文。状态直接说明已处理数量、待核验数量和实际 Credits。空状态给出当前可做的操作。筛选结果保留「近 30 天」「近 7 天」「前 7 天」的完整区分。

## Components

- **按钮** 以陶土色填充突出当前任务的主操作，其他操作使用白底描边或文字样式。禁用按钮仍保留清晰标签。
- **字段** 保留可见标签，上下限组成一对。提示或校验消息紧邻其字段，键盘焦点沿控件外缘显示。
- **结果表** 列宽优先保障商品名、ASIN、通过状态和两期得分。金额和数值列对齐。状态以颜色加文字传达，复选框保留可辨认的可用与禁用状态。
- **状态与空态** 区分正在初筛、限频等待、部分完成、可续跑和补查完成。信息变化时显示真实数量和费用。

## Do's and Don'ts

- 使用真实数据、页面原有术语和可执行的按钮文案。
- 让数据、筛选条件和状态承担视觉重点，装饰保持克制。
- 现有批次、初筛、补查、续跑和结果集的交互由前端脚本绑定。修改布局时保留这些入口和必要的语义与选择器。
