@echo off
rem Chan 投研工作台 UI 原型启动脚本
rem 功能: 在本机 8686 端口启动静态服务并打开浏览器
cd /d "%~dp0webui"
where python >nul 2>nul
if not %errorlevel%==0 goto nopython
echo 投研工作台(演示)已启动: http://localhost:8686/index.html
echo 关闭本窗口即可停止服务.
start "" "http://localhost:8686/index.html"
python -m http.server 8686
goto end
:nopython
echo 未检测到 python, 直接用浏览器打开页面...
start "" "index.html"
pause
:end
