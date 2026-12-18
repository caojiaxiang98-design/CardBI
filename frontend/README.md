# CardBI frontend

From this directory, with Node.js 22.13 or later:

```powershell
npm ci
npm test
npm run dev
```

Open the local Vite URL to view reports and manage collection. The local API accepts requests without an access token. Log in to SmartBI CLI with the configured account before starting collection. Vite forwards relative `/api` requests to `http://127.0.0.1:8092`. Both startup scripts bind to `127.0.0.1` for local use.

- **交易报告** sends the selected dates and optional filters to `POST /api/reports`. Open a saved result by ID using `GET /api/reports/{id}`. PNG export renders the displayed snapshot in a full-width report layout, including its tables and charts.
- **数据采集** uses the source catalog to populate the advanced filters. Leave both dates empty for the server's default day. Leave the start empty with an explicit end date to collect that single day. The selected job refreshes while it has queued or running units.
- Expand a unit for its daily counts. Imported days carry a CSV count verified against the source count. For a source-zero window with no CSV, the source count is shown once for the window and the CSV count is absent. Retry creates a new job for the selected unit. A pending review requires an explicit upstream-idle confirmation.

`npm test` runs local queue contract checks. It does not call the API or start collection.
