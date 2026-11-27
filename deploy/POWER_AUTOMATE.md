# Private OneDrive / SharePoint files via Power Automate

The portal keeps a copy of every linked document in its database. Links shared as **"Anyone with the link"**
download on their own. Files shared only inside Niveshaay need a Microsoft sign-in. Instead of an Azure app,
a Power Automate flow can fetch them: the flow runs under your own Microsoft login, so it can open whatever you
can open.

What it can't do: "Sign in with Microsoft" for the portal itself, or private **Google** files.

## Licence

The flow starts with **When an HTTP request is received**, a *Premium* trigger. If your account doesn't have
Power Automate Premium, Power Automate offers a free trial when you add it. Without Premium, the two other ways are
an Azure app (free, about 10 minutes for IT) or sharing those few files as "Anyone with the link".

## Build the flow (about 10 minutes)

1. Go to **make.powerautomate.com** → **Create** → **Instant cloud flow** → **Skip**. Name it `SB portal file fetch`.
2. Trigger: search **When an HTTP request is received**.
   * *Who can trigger the flow*: **Anyone** (the link itself is the password: keep it private).
   * *Request Body JSON Schema*: paste
     ```json
     {"type": "object", "properties": {"url": {"type": "string"}, "resolved": {"type": "string"},
      "share_id": {"type": "string"}, "site": {"type": "string"}}}
     ```
3. **+ New step** → **SharePoint** → **Send an HTTP request to SharePoint**.
   * *Site Address*: **Enter custom value** → pick **site** from the trigger (dynamic content).
   * *Method*: `GET`
   * *Uri*: type `_api/v2.0/shares/`, then pick **share_id** from the trigger, then type `/driveItem/content`
4. **+ New step** → **Response**.
   * *Status Code*: `200`
   * *Body*: pick **Body** from *Send an HTTP request to SharePoint*.
5. **Save**. Open the trigger again and copy the **HTTP URL** it now shows.
6. Add it to `.env` on the computer running the portal and restart the portal:
   ```
   POWER_AUTOMATE_URL=https://prod-...logic.azure.com/workflows/.../triggers/manual/paths/invoke?...&sig=...
   ```

The next daily document check (or **Try again** on a document) then saves the private OneDrive / SharePoint files.
Each run shows in the flow's *Run history*, so you can see exactly which files it fetched.
