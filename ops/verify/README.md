# R0.5 隔离的**可重复验证**套件

这些脚本在**小白马**上以 `alpha-svc` 身份跑（那才是真实的隔离身份）。
本地跑没有意义——`dorgu` 有全权限，验不出任何东西。

## 怎么跑

```powershell
# 一次性：把脚本放到能解析 node_modules 的目录
Copy-Item ops\verify\sandbox_check.js D:\dsh\dsh-app\
Copy-Item ops\verify\subagent_check.js D:\dsh\dsh-app\
Copy-Item ops\verify\svc_check.py       D:\dsh\ops\

# 四项一起验（任务以 alpha-svc 运行）
schtasks /create /tn R05FV /tr D:\dsh\ops\fv.cmd /sc once /st 23:59 `
          /ru alpha-svc /rp <密码> /f
schtasks /run /tn R05FV
Get-Content D:\dsh\alpha\work\final_verify.out
```

## 四项分别验什么

| 脚本 | 验什么 | 通过标准 |
|---|---|---|
| `r0_5_acl_harden.py --check` | 隔离基线 | 控制面对 alpha-svc **只有只读**；凭据**完全无权** |
| `sandbox_check.js` | DSH 沙箱能不能用 | `init OK` + 子进程 `exit 0` + 真能执行命令 + 能列目录 |
| `subagent_check.js` | 子代理模型白名单 | 只允许百炼 `dashscope-tokenplan` 路线 |
| `svc_check.py` | 受保护服务接口 | 目标注入/预算报表 rc=0；**`set-limit` 必须被拒** |

## 为什么值得留这套东西

2026-12-12 的教训：**ACL 是会被改坏的，而且坏得不容易发现**——
`icacls /grant:r` 会清掉继承来的 ACE，
症状是"Alpha 突然连只读命令都跑不了"（报 Win32 5），
但看起来像"沙箱坏了"或"权限不够"。

⇒ 这套脚本让"隔离是否还在"变成**一条命令能回答的问题**，
而不是靠人记得复查。

⚠️ 顺带注意：`alpha-svc` 的密码在创建任务时用 `-rp` 传参，
`schtasks` 会把它明文留在任务定义里 ⇒ 定期换密码并重建任务。
