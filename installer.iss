; Inno Setup script for TapsyncSHP (https://jrsoftware.org/isinfo.php)
;
;   build.ps1 -Installer      builds the exe, then this installer
;   ISCC.exe /DAppVersion=7.0 /DSourceDir=dist\TapsyncSHP installer.iss
;
; Per-user install (no admin rights) into %LOCALAPPDATA%\Programs\TapsyncSHP, so
; the app can keep writing tapo_devices.json / .env / logs next to the exe, and
; an update installs over the old version without touching those files.

#ifndef AppVersion
  #define AppVersion "0.0"
#endif
#ifndef SourceDir
  #define SourceDir "dist\TapsyncSHP"
#endif

[Setup]
AppId={{6C2E7B4E-3E1A-4F59-9D0B-7A5E2C1F8B31}
AppName=TapsyncSHP
AppVersion={#AppVersion}
AppVerName=TapsyncSHP {#AppVersion}
AppPublisher=TapsyncSHP contributors
AppPublisherURL=https://github.com/shpghc123-maker/TapsyncSHP
AppSupportURL=https://github.com/shpghc123-maker/TapsyncSHP/issues
DefaultDirName={localappdata}\Programs\TapsyncSHP
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=dist
OutputBaseFilename=TapsyncSHP-{#AppVersion}-Setup
SetupIconFile=assets\icon.ico
UninstallDisplayIcon={app}\TapsyncSHP.exe
LicenseFile=LICENSE
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes

[Languages]
Name: "spanish"; MessagesFile: "compiler:Languages\Spanish.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "startup"; Description: "Iniciar TapsyncSHP con Windows / Start with Windows"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\TapsyncSHP"; Filename: "{app}\TapsyncSHP.exe"
Name: "{autodesktop}\TapsyncSHP"; Filename: "{app}\TapsyncSHP.exe"; Tasks: desktopicon
; --startup: sync at once from the tray, without a window
Name: "{userstartup}\TapsyncSHP"; Filename: "{app}\TapsyncSHP.exe"; Parameters: "--startup"; Tasks: startup

[Run]
Filename: "{app}\TapsyncSHP.exe"; Description: "{cm:LaunchProgram,TapsyncSHP}"; Flags: nowait postinstall skipifsilent
Filename: "https://github.com/shpghc123-maker/TapsyncSHP#support-the-project"; Description: "Apoyar TapsyncSHP (donaciones) / Support TapsyncSHP"; Flags: shellexec postinstall skipifsilent unchecked nowait
