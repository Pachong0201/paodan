#ifndef AppVersion
  #define AppVersion "5.1.0"
#endif

[Setup]
AppId={{9E5C1B2A-6D84-4C3B-9F7E-2A4D8B1E5100}}
AppName=报社爆料筛选操作台
AppVersion={#AppVersion}
AppPublisher=报社编辑技术组
DefaultDirName={localappdata}\Programs\PaodanWorkbench
DefaultGroupName=报社爆料筛选操作台
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
SetupIconFile=..\..\assets\paodan_workbench.ico
UninstallDisplayIcon={app}\PaodanWorkbench.exe
CloseApplications=yes
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
OutputDir=..\..\dist\installer
OutputBaseFilename=Paodan_Workbench_Setup_{#AppVersion}
ArchitecturesAllowed=x64compatible
ArchitecturesInstallInSixtyFourBitMode=x64compatible

[Languages]
Name: "default"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式（报社爆料筛选操作台）"; GroupDescription: "快捷方式选项："

[Files]
Source: "..\..\dist\PaodanWorkbench\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\报社爆料筛选操作台"; Filename: "{app}\PaodanWorkbench.exe"
Name: "{group}\卸载报社爆料筛选操作台"; Filename: "{uninstallexe}"
Name: "{autodesktop}\报社爆料筛选操作台"; Filename: "{app}\PaodanWorkbench.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\PaodanWorkbench.exe"; Description: "立即启动 报社爆料筛选操作台"; Flags: nowait postinstall skipifsilent

; 说明：卸载时仅删除程序安装目录 {app}，默认保留 {localappdata}\PaodanWorkbench\data 中的历史邮件与复核数据库。
