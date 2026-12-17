# 立绘来源

| 文件 | 角色 | 来源 |
| --- | --- | --- |
| `router-*.webp`（含空闲小动作和眨眼小块）、`avatar.webp`、`router-poses.gif`，以及上级目录的 `logo.png`、`favicon*`、`icon-*`、`apple-touch-icon.png` | router「值班助手」 | 本项目原创，2026-12-16 用 Codex CLI 自带的图像生成工具生成，随仓库以 MIT 许可分发 |

## worker 的立绘

仓库里不带 worker 的图。作者自用的那几张是社区同人作品，著作权归原作者，不能随仓库分发。没有图时页面照常工作：worker 显示成写着 CLI 名字的小牌子。

要给 worker 配图，把透明底的 WebP（高约 520 像素）放到本目录：

| 文件名 | 什么时候显示 |
| --- | --- |
| `worker-<cli>.webp` | 标准立绘：刚入场时，以及下面某张图缺失时 |
| `worker-<cli>-work.webp`、`worker-<cli>-search.webp` | 处理中，两张来回换 |
| `worker-<cli>-ask.webp` | 等本人回答、等选仓库、受阻 |
| `worker-<cli>-wait.webp` | 排队、克隆仓库中 |
| `worker-<cli>-done.webp` | 完成，把结果交回 router |

`<cli>` 是 `claude`、`codex`、`dsh` 之一。同一个 CLI 的几张图用同一画幅、人物同样大小、脚底对齐，切换时才不会跳。请只放你有权使用的图。
