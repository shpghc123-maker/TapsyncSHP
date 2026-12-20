; Inno Setup script for TapsyncHP (https://jrsoftware.org/isinfo.php)
;
;   build.ps1 -Installer      builds the exe, then this installer
;   ISCC.exe /DAppVersion=6.0 /DSourceDir=dist\TapsyncHP installer.iss
;
; Per-user install (no admin rights) into %LOCALAPPDATA%\Programs\TapsyncHP, so
; the app can keep writing tapo_devices.json / .env / logs next to the exe, and
; an update installs over the old version without touching those files.

#ifndef AppVersion
  #define AppVersion "0.0"
#endif
#ifndef SourceDir
  #define SourceDir "dist\TapsyncHP"
#endif

[Setup]
AppId={{6C2E7B4E-3E1A-4F59-9D0B-7A5E2C1F8B31}
AppName=TapsyncHP
AppVersion={#AppVersion}
AppVerName=TapsyncHP {#AppVersion}
AppPublisher=TapsyncHP contributors
AppPublisherURL=https://github.com/shpghc123-maker/TapsyncHP
AppSupportURL=https://github.com/shpghc123-maker/TapsyncHP/issues
DefaultDirName={localappdata}\Programs\TapsyncHP
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=dist
OutputBaseFilename=TapsyncHP-{#AppVersion}-Setup
SetupIconFile=assets\icon.ico
UninstallDisplayIcon={app}\TapsyncHP.exe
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
Name: "startup"; Description: "Iniciar TapsyncHP con Windows / Start with Windows"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\TapsyncHP"; Filename: "{app}\TapsyncHP.exe"
Name: "{autodesktop}\TapsyncHP"; Filename: "{app}\TapsyncHP.exe"; Tasks: desktopicon
Name: "{userstartup}\TapsyncHP"; Filename: "{app}\TapsyncHP.exe"; Tasks: startup

[Run]
Filename: "{app}\TapsyncHP.exe"; Description: "{cm:LaunchProgram,TapsyncHP}"; Flags: nowait postinstall skipifsilent
