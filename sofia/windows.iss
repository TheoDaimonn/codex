[Setup]
AppId={{1EBCEA51-33CF-48EE-9736-CCEFA1F0DE59}
AppName=Sofia
AppVersion={#ProductVersion}
DefaultDirName={localappdata}\Programs\Sofia
DefaultGroupName=Sofia
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir={#OutputDir}
OutputBaseFilename=product
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\sofia.exe

[Languages]
Name: "ru"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "{#BundleDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Sofia"; Filename: "{app}\sofia.exe"
Name: "{autodesktop}\Sofia"; Filename: "{app}\sofia.exe"

[Run]
Filename: "{app}\sofia.exe"; Description: "{cm:LaunchProgram,Sofia}"; Flags: nowait postinstall skipifsilent
