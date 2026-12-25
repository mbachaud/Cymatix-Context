# What the Windows uninstaller does besides deleting the app.
#
# Installing an update runs the uninstaller of the version before, too. Then
# none of this may happen, or every update would erase the user's setup.
!macro removeBrowserFile NAME
  Delete "$APPDATA\${PRODUCT_NAME}\${NAME}"
  RMDir /r "$APPDATA\${PRODUCT_NAME}\${NAME}"
!macroend

!macro customUnInstall
  ${ifNot} ${isUpdated}
    # A silent uninstall keeps the stores.
    StrCpy $R8 ""
    MessageBox MB_YESNO|MB_ICONQUESTION|MB_DEFBUTTON2 "Also delete your knowledge stores?$\r$\n$\r$\nThey hold everything Cymatix has read and learned, and cannot be brought back. Choose No to keep them." /SD IDNO IDNO keepStores
    StrCpy $R8 " --delete-data"
    keepStores:

    ${if} $installMode == "all"
      SetShellVarContext current
    ${endif}
    # The settings are read from the folder the engine starts in.
    SetOutPath "$APPDATA\${PRODUCT_NAME}"
    nsExec::ExecToLog '"$INSTDIR\resources\engine\cymatix-rs.exe" uninstall --yes$R8'
    Pop $R9
    ${if} $R9 != "0"
      MessageBox MB_OK|MB_ICONEXCLAMATION "Some parts of Cymatix could not be removed, for example because a chat program still uses them. Your knowledge stores are safe unless you chose to delete them." /SD IDOK
    ${endif}
    SetOutPath $TEMP

    # Starting at login.
    DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "${APP_ID}"
    DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run" "${APP_ID}"

    # What the browser in the app keeps, by name: the settings and the stores
    # are in the same folder. The list is that of src/remove.js.
    !insertmacro removeBrowserFile ".updaterId"
    !insertmacro removeBrowserFile "blob_storage"
    !insertmacro removeBrowserFile "Cache"
    !insertmacro removeBrowserFile "Code Cache"
    !insertmacro removeBrowserFile "Cookies"
    !insertmacro removeBrowserFile "Cookies-journal"
    !insertmacro removeBrowserFile "Crashpad"
    !insertmacro removeBrowserFile "DawnCache"
    !insertmacro removeBrowserFile "DawnGraphiteCache"
    !insertmacro removeBrowserFile "DawnWebGPUCache"
    !insertmacro removeBrowserFile "declarative_performance_observer.db"
    !insertmacro removeBrowserFile "declarative_performance_observer.db-journal"
    !insertmacro removeBrowserFile "DevToolsActivePort"
    !insertmacro removeBrowserFile "Dictionaries"
    !insertmacro removeBrowserFile "DIPS"
    !insertmacro removeBrowserFile "DIPS-shm"
    !insertmacro removeBrowserFile "DIPS-wal"
    !insertmacro removeBrowserFile "GPUCache"
    !insertmacro removeBrowserFile "GPUPersistentCache"
    !insertmacro removeBrowserFile "GrShaderCache"
    !insertmacro removeBrowserFile "IndexedDB"
    !insertmacro removeBrowserFile "Local State"
    !insertmacro removeBrowserFile "Local Storage"
    !insertmacro removeBrowserFile "lockfile"
    !insertmacro removeBrowserFile "Network"
    !insertmacro removeBrowserFile "Network Persistent State"
    !insertmacro removeBrowserFile "Partitions"
    !insertmacro removeBrowserFile "Preferences"
    !insertmacro removeBrowserFile "Service Worker"
    !insertmacro removeBrowserFile "Session Storage"
    !insertmacro removeBrowserFile "Shared Dictionary"
    !insertmacro removeBrowserFile "shared_proto_db"
    !insertmacro removeBrowserFile "ShaderCache"
    !insertmacro removeBrowserFile "SharedStorage"
    !insertmacro removeBrowserFile "TransportSecurity"
    !insertmacro removeBrowserFile "Trust Tokens"
    !insertmacro removeBrowserFile "Trust Tokens-journal"
    !insertmacro removeBrowserFile "VideoDecodeStats"
    !insertmacro removeBrowserFile "WebStorage"
    RMDir /r "$LOCALAPPDATA\cymatix-desktop-updater"
    ${if} $installMode == "all"
      SetShellVarContext all
    ${endif}
  ${endif}
!macroend
