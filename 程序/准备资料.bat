@echo off
setlocal
chcp 65001 >nul
if not exist "%~dp0..\配置资料" mkdir "%~dp0..\配置资料"
if not exist "%~dp0..\运行记录" mkdir "%~dp0..\运行记录"
if not exist "%~dp0..\批量账号.xlsx" (
    copy /y "%~dp0..\模板\批量账号模板.xlsx" "%~dp0..\批量账号.xlsx" >nul
    if errorlevel 1 exit /b 1
)
if not exist "%~dp0..\配置资料\批量资料.json" (
    copy /y "%~dp0..\模板\批量资料模板.json" "%~dp0..\配置资料\批量资料.json" >nul
    if errorlevel 1 exit /b 1
)
if not exist "%~dp0..\配置资料\单套资料.json" (
    copy /y "%~dp0..\模板\单套资料模板.json" "%~dp0..\配置资料\单套资料.json" >nul
    if errorlevel 1 exit /b 1
)
if not exist "%~dp0..\配置资料\输入节奏.json" (
    copy /y "%~dp0..\模板\输入节奏模板.json" "%~dp0..\配置资料\输入节奏.json" >nul
    if errorlevel 1 exit /b 1
)
if not exist "%~dp0..\配置资料\邮箱原始资料.txt" (
    copy /y "%~dp0..\模板\邮箱原始资料模板.txt" "%~dp0..\配置资料\邮箱原始资料.txt" >nul
    if errorlevel 1 exit /b 1
)
if not exist "%~dp0..\配置资料\人员资料.txt" (
    copy /y "%~dp0..\模板\人员资料模板.txt" "%~dp0..\配置资料\人员资料.txt" >nul
    if errorlevel 1 exit /b 1
)
if not exist "%~dp0..\配置资料\自动填表设置.json" (
    copy /y "%~dp0..\模板\自动填表设置模板.json" "%~dp0..\配置资料\自动填表设置.json" >nul
    if errorlevel 1 exit /b 1
)
exit /b 0
