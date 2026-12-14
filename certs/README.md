# Extra trusted certificates

Put your antivirus's or company network's root certificate here if it re-signs HTTPS
(errors such as "certificate verify failed" or "self-signed certificate in certificate chain").

- Export it from Windows as **Base-64 encoded X.509 (.CER)**: Win+R, `certmgr.msc`,
  Trusted Root Certification Authorities, Certificates, right-click it, All Tasks, Export.
- Save it in this folder as `.cer`, `.crt` or `.pem`, then rebuild: `docker compose up -d --build`.

Both the build (Python, Chromium and npm downloads) and the running app (data sources,
custom KPIs in the browser, Claude, Mattermost) then trust it, with normal certificate
checks for everything else. Files you put here are not committed (see `.gitignore`).
