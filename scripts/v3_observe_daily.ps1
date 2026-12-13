$ErrorActionPreference = 'Continue'
$name = 'R05OBS'
Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue

# 每天一次的行为汇总（**只读**，不调用模型、不与 Alpha 交互）。
$act = New-ScheduledTaskAction -Execute 'D:\dsh\ops\observe_daily.cmd'
$trg = New-ScheduledTaskTrigger -Daily -At '08:40'
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
$prn = New-ScheduledTaskPrincipal -UserId 'MINGT\alpha-svc' -LogonType Password -RunLevel Limited

try {
    Register-ScheduledTask -TaskName $name -Action $act -Trigger $trg -Principal $prn -Settings $set -Force -ErrorAction Stop | Out-Null
    $t = Get-ScheduledTask -TaskName $name
    Write-Output ('OK | ' + $t.State + ' | ' + $t.Principal.UserId)
} catch {
    Write-Output ('ERR: ' + $_.Exception.Message)
}
