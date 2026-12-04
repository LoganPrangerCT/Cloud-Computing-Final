# Fantasy Lab

Fantasy Lab combines lineup analysis, player values, trade comparisons, and draft grades. Azure Functions stores league snapshots in Azure Table Storage and runs batch rankings-coverage validation.

## Live URLs

- [Public Fantasy Lab](https://stfantasylabfinallp.z14.web.core.windows.net/)
- [Azure League Library](https://fn-fantasylabfinallp.azurewebsites.net/app/dashboard)
- [Hosted API base URL](https://fn-fantasylabfinallp.azurewebsites.net/api) (requires `x-api-key`)

## Run locally

```powershell
python -m pip install -r api/requirements.txt
```

To serve the frontend locally:

```powershell
python -m http.server 8765 --bind 127.0.0.1
```

Open `http://127.0.0.1:8765/web/`.

To run the Azure Functions API locally, copy `api/local.settings.example.json` to `api/local.settings.json`, set a local key, and run `func start` from `api/`.

## API routes

Every route under `/api` requires the `x-api-key` header.

| Method and path | Input | Success |
|---|---|---|
| `POST /api/leagues` | `{"leagueId":"<Sleeper ID>"}` or `{"league":{...}}` | `201 Created` |
| `GET /api/leagues` | None | `200 OK` |
| `GET /api/leagues/{id}` | Saved UUID | `200 OK` |
| `PUT /api/leagues/{id}` | Saved UUID + payload | `200 OK` |
| `DELETE /api/leagues/{id}` | Saved UUID | `200 OK` |
| `PATCH /api/leagues/validate` | None | `200 OK` |
