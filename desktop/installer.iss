; Inno Setup script for Travel Recap Windows x86_64 Installer
#ifndef MyAppVersion
  #define MyAppVersion "0.1.1"
#endif

[Setup]
AppId={{8F2E4C9A-7B1D-4E53-9A14-3C7D8E2F1A09}
AppName=Travel Recap
AppVersion={#MyAppVersion}
AppPublisher=Willy Zhang
AppPublisherURL=https://github.com/willyzha/travel-recap
DefaultDirName={autopf}\Travel Recap
DefaultGroupName=Travel Recap
PrivilegesRequired=lowest
SetupIconFile=..\desktop\assets\icon.ico
UninstallDisplayIcon={app}\TravelRecap.exe
OutputDir=..\release_out
OutputBaseFilename=TravelRecap-windows-x86_64-setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\TravelRecap\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Travel Recap"; Filename: "{app}\TravelRecap.exe"
Name: "{autodesktop}\Travel Recap"; Filename: "{app}\TravelRecap.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\TravelRecap.exe"; Description: "{cm:LaunchProgram,Travel Recap}"; Flags: nowait postinstall skipifsilent

[Code]
procedure CloseRunningTravelRecap();
var
  ResultCode: Integer;
begin
  // TravelRecap.exe runs as a windowless background server (the UI is Edge/Chrome --app),
  // so Windows Restart Manager cannot close it via WM_CLOSE. Terminate cleanly before updating files.
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM TravelRecap.exe /T', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(600);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  CloseRunningTravelRecap();
  Result := '';
end;

function InitializeUninstall(): Boolean;
begin
  CloseRunningTravelRecap();
  Result := True;
end;
