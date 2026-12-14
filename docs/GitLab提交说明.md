# 湖南科技大学校赛 GitLab 提交速查清单（DCU2026-036 / tool-036）

> 请登录学校自建 GitLab：`http://49.123.2.121/users/sign_in`（截止时间：**2026-12-20**）。  
> 本队第三赛道项目路径已确认：**`http://49.123.2.121/woligedou/tool-036`**（Git HTTP 克隆地址：`http://49.123.2.121/woligedou/tool-036.git`）。

---

## 0. 提交红线核对（按《作品提交说明》逐条自查）

1. **项目可见性**：必须保持 **Private（私有）**，严禁更改为公开或向其他参赛队伍开放权限。
2. **克隆地址**：必须从本队项目页复制 HTTP 克隆地址，**不能**把登录地址 `http://49.123.2.121/users/sign_in` 直接当作仓库克隆地址。
3. **项目名与 Issue 标题**：严格按组织方分配的项目名与“最终提交-赛道标识-参赛编号-阶段”格式填写（如 `最终提交-tool-036-预赛`）。
4. **更新提交规范**：正式提交前若需更新代码或材料，须**先推送新版本到 `main` 分支**，再在**同一个 Issue** 下追加新的完整 Commit SHA 并注明「更新提交」。
5. **待提交仓库内置大文件（已配置 Git LFS）**：已将 `demo/Screenrecording_20261214_123326.mp4`、`demo/video_20261214_103402.mp4` 与 `release/EchoClass-win64.zip` 纳入比赛待推送目录的 Git LFS 跟踪。

---

## 1. GitLab 项目简介（直接复制粘贴到仓库 Settings -> Project description）

```text
参赛编号：DCU2026-036（项目标识：tool-036） | 赛道：第三赛道 AI作品创新应用 | 学院：计算机科学与工程学院 | 队伍名称：Participation counts | 成员：肖佳旺 | 指导教师：何大成 | 作品名称：EchoClass — 面向听障学生的课堂实时语义重构与动态思维导图工作台
```

---

## 2. 推送到学校 GitLab 的命令参考

> 推送前务必确认仓库根目录不存在真实密钥文件（`.env`、`data/user_settings.json`、`data/echoclass.db` 均已被 `.gitignore` 屏蔽）。

### 直接在整理好的比赛目录一键同步并推送到学校 GitLab：

> `C:\Users\ASUS\Desktop\比赛作品\EchoClass` 已完成 Git LFS 初始化、大文件提交与 `gitlab` 远程仓库关联。注意：学校分配的空仓已有初始提交 `dab6e485...`，因此首次推送前先执行 `pull --allow-unrelated-histories -X ours` 合并保留我方全部文件（不会丢文件、也无需强推受保护分支）：

```powershell
# 1. 进入已准备好的比赛提交仓库
cd C:\Users\ASUS\Desktop\比赛作品\EchoClass

# 2. 拉取并合并组织方初始提交（保留本队全部作品文件）
git pull gitlab main --allow-unrelated-histories -X ours

# 3. 推送 main 分支及全部 Git LFS 大文件（提示输入学校 GitLab 账号与密码/Token）
git push -u gitlab main

# 4. 复制输出后的 40 位完整 Commit SHA，用于填写下方 Issue
git rev-parse HEAD
```

---

## 3. GitLab「最终提交」Issue 登记模板

在学校 GitLab 仓库页面左侧点击 **Issues -> New issue**：

- **Title（标题）**（请保持与组织方分配项目名完全一致）：
  ```text
  最终提交-tool-036-预赛
  ```

- **Description（正文）**（补齐你的项目 URL 与上一步查到的完整 Commit SHA）：
  ```markdown
  - **赛道**：第三赛道（AI 作品创新应用）
  - **阶段**：预赛
  - **参赛编号**：DCU2026-036（项目标识：tool-036）
  - **学院**：计算机科学与工程学院
  - **队伍名称**：Participation counts
  - **成员**：肖佳旺
  - **指导教师**：何大成
  - **作品名称**：EchoClass — 面向听障学生的课堂实时语义重构与动态思维导图工作台
  - **项目链接**：http://49.123.2.121/woligedou/tool-036
  - **提交分支**：main
  - **完整提交编号（Commit SHA）**：<运行 git rev-parse HEAD 得到的 40 位哈希>
  - **运行与核验入口**：
    1. Windows 离线发行包：解压 `release/EchoClass-win64.zip` 后直接双击 `EchoClass.exe` 运行（内置 FunASR ONNX 离线权重，无需登录账号，按引导填入 API Key 或连本机 Ollama 即可体验完整功能；未填 Key 亦可降级运行本地实时字幕）。
    2. 源码运行与自动测试：`python tests/run_all.py`（全部 25 组测试通过），`python scripts/desktop_app.py` 一键启动本地工作台。
  - **附带材料清单**：报名表（`docs/报名表-tool-036-DCU2026-036.docx`）、作品说明书（`docs/作品说明书.md` 与 `docs/作品说明书-DCU2026-036-EchoClass.docx`）、演示视频（`demo/Screenrecording_20261214_123326.mp4`、`demo/video_20261214_103402.mp4`）、完整源代码与 Windows 离线发行包（`release/EchoClass-win64.zip`）。
  ```
