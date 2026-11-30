@echo off
setlocal EnableExtensions

cd /d "%~dp0"
echo Текущая папка: %CD%

set /p MSG="Сообщение коммита [Enter = update]: "
if "%MSG%"=="" set "MSG=update"

echo [1/3] git add -A
git add -A || (pause & exit /b 1)

echo [2/3] git commit
git diff --cached --quiet
if errorlevel 1 (
    git commit -m "%MSG%" || (pause & exit /b 1)
) else (
    echo Изменений для коммита нет.
)

echo [3/3] git push
git push -u origin main
if errorlevel 1 (
    echo Пробую подтянуть изменения с GitHub...
    git pull origin main --rebase --autostash || (pause & exit /b 1)
    git push -u origin main || (pause & exit /b 1)
)

echo Готово!
pause