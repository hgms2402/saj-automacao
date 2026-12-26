<#
.SYNOPSIS
    Configura ou remove a tarefa agendada no Windows Task Scheduler para rodar a automação do SAJ X vezes ao dia.
.EXAMPLE
    .\setup_agendador.ps1 -Horarios @("08:30","13:30","17:30") -AcordarComputador
.EXAMPLE
    .\setup_agendador.ps1 -Remover
#>
param(
    [string]$NomeTarefa = "SAJ_Automacao_Download_PDFs",
    [string[]]$Horarios = @("08:30", "13:30", "17:30"),
    [switch]$AcordarComputador,
    [switch]$Remover
)

$ErrorActionPreference = "Stop"

if ($Remover) {
    Unregister-ScheduledTask -TaskName $NomeTarefa -Confirm:$false -ErrorAction SilentlyContinue
    Write-Output "Tarefa '$NomeTarefa' removida (se existia)."
    exit 0
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$batPath = Join-Path $scriptDir "executar_agendado.bat"
if (-not (Test-Path $batPath)) {
    throw "Arquivo não encontrado: $batPath"
}

$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$batPath`""
$triggers = @()
foreach ($h in $Horarios) {
    $triggers += New-ScheduledTaskTrigger -Daily -At $h
}

# RPA de interface gráfica precisa rodar na sessão interativa do usuário logado (LogonType Interactive)
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -WakeToRun:$AcordarComputador `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $NomeTarefa `
    -Action $action `
    -Trigger $triggers `
    -Principal $principal `
    -Settings $settings `
    -Description "Executa a extração automática de PDFs do SAJ/PG5 (TJAL) nas 4 filas configuradas." `
    -Force | Out-Null

Write-Output "Tarefa '$NomeTarefa' configurada com sucesso!"
Write-Output ("Horários diários: " + ($Horarios -join ", "))
Write-Output ("Acordar computador (S3/Hibernação): " + [bool]$AcordarComputador)
Write-Output "ATENÇÃO: Para interação com o SAJ/PG5, a sessão do Windows precisa estar desbloqueada e a VPN FortiClient conectada."
