[Setup]
AppId={{8F4B2C1A-9E3D-4A7B-B6C5-1D2E3F4A5B6C}
AppName=StudyFlow - Life & Routine Planner
AppVersion=1.0.0
AppPublisher=Ashish
DefaultDirName={autopf}\StudyFlow
DefaultGroupName=StudyFlow
SetupIconFile=E:\My Totel Project\To-Do-List\app.ico
UninstallDisplayIcon={app}\StudyFlow.exe
OutputDir=installer_output
OutputBaseFilename=StudyFlow-Setup-v1.0.0
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: checkablealone

[Files]
Source: "E:\My Totel Project\To-Do-List\build_out\main.dist\StudyFlow.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "E:\My Totel Project\To-Do-List\build_out\main.dist\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\StudyFlow"; Filename: "{app}\StudyFlow.exe"
Name: "{group}\{cm:UninstallProgram,StudyFlow}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\StudyFlow"; Filename: "{app}\StudyFlow.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\StudyFlow.exe"; Description: "{cm:LaunchProgram,StudyFlow}"; Flags: nowait postinstall skipifsilent
