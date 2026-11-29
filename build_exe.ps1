# build_exe.ps1 - 自动安装依赖并打包现代 UI 独立 EXE
$ErrorActionPreference = "Stop"

Write-Host ">>> 正在安装 CustomTkinter 与 PyInstaller..." -ForegroundColor Cyan
python -m pip install --upgrade customtkinter pyinstaller

Write-Host ">>> 正在编译 COH3_Mod_Studio.exe..." -ForegroundColor Cyan
python -m PyInstaller --noconfirm --onefile --windowed --collect-all customtkinter --name "COH3_Mod_Studio" "coh3_studio.py"

if (Test-Path ".\dist\COH3_Mod_Studio.exe") {
    Copy-Item ".\dist\COH3_Mod_Studio.exe" ".\COH3_Mod_Studio.exe" -Force
    Remove-Item ".\build", ".\dist", ".\COH3_Mod_Studio.spec" -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host "=====================================================" -ForegroundColor Green
    Write-Host " 编译完成！独立桌面软件已生成：COH3_Mod_Studio.exe" -ForegroundColor Green
    Write-Host "=====================================================" -ForegroundColor Green
}