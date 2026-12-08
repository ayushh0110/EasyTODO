# Creates a shortcut in your Startup folder so Voice Todo launches when you log in.
# Remove it again with:  Remove-Item "$([Environment]::GetFolderPath('Startup'))\Voice Todo.lnk"
$pythonw = (Get-Command pythonw).Source
$script  = Join-Path $PSScriptRoot "voice_todo.pyw"
$lnk     = Join-Path ([Environment]::GetFolderPath("Startup")) "Voice Todo.lnk"

$sh = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
$sh.TargetPath       = $pythonw
$sh.Arguments        = "`"$script`""
$sh.WorkingDirectory = $PSScriptRoot
$sh.Save()
Write-Host "Added: $lnk"
