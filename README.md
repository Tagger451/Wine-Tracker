# Family wine & spirits list

Snap a photo of a wine or spirits label, score it from 1 to 10, and never forget
again. The whole family shares one list, and everyone keeps their own scores
("Mom: 9/10 · Loved it, Dad: 3/10 · Not for me").

There's no server at home any more:

- **The app** is a few plain files (`web/wine/`) served by Hostinger at
  `https://yourdomain.com/wine/`, with free HTTPS. Hostinger pulls them from GitHub, so a merge to `main` updates
  the site by itself.
- **The data** lives in a free Supabase project: a Postgres database, a private
  bucket for label photos, and email sign-in.
- **Label reading and prices** run in a Supabase Edge Function (`supabase/functions/claude`)
  that holds the Anthropic API key, so the key never reaches a phone.
- **A daily GitHub job** pings the database so the free project never pauses.

## How it works

- **Sign in with a code.** Type your email, get a 6-digit code, type it in. Only
  emails in the `family` table can sign in, and each email is a person's name
  in the app. Phones stay signed in.
- **Online only.** Everything is saved straight to Supabase. With no signal, the
  app says "No connection. Check your signal and try again." and keeps what you
  typed, so you just tap Save again. In a store with no service, take photos
  with the camera, then use **Add from photos you already took** later: pick
  several at once and they open one after another.
- **Photos are redrawn on the phone** before upload. That shrinks them and drops
  the camera's hidden details (GPS location, time, phone model). Label reading
  crops the picture to just the label.
- **Scores from 1 to 10**, grouped for the filters: 1-4 is "Not for me", 5-7 is
  "It's fine" and 8-10 is "Loved it". Everyone sees everyone's scores, and each
  person can only change their own (the database enforces it).
- **Wine and spirits.** Spirits have a distillery, a spirit type, an age
  statement and ABV (type `45` or `90 proof`). The All / Wine / Spirits tabs pick
  what the list shows.
- **Prices.** Find price (or snapping a label) has Claude search Total Wine
  first, then another well-known US store. A price you type in is saved as
  "Josh paid".
- **Filter, sort, search and CSV export** ("Download the list as CSV" at the bottom).

## Setting it up

You do these once. Nothing here needs a key or password pasted into a chat:
each one goes straight into the place named.

### 1. Supabase

1. Create a free project at [supabase.com](https://supabase.com). Keep the
   database password you choose in your password manager.
2. Put the project's address and public key in `web/wine/config.js` (edit it on
   GitHub with the pencil icon): **Project Settings > API Keys** has the
   publishable key (`sb_publishable_...`), and **Project Settings > Data API**
   (or the **Connect** button) has the Project URL. Both are meant to be public.
3. In GitHub, **Settings > Secrets and variables > Actions > New repository
   secret**, add:
   - `SUPABASE_ACCESS_TOKEN`: make one at **supabase.com > Account > Access Tokens**.
   - `SUPABASE_DB_PASSWORD`: the database password from step 1.

   Then **Actions > Deploy Supabase > Run workflow**. It creates the tables,
   the security rules and the photo bucket, and deploys the Claude function. It
   runs again by itself whenever `supabase/` changes on `main`.
4. In the Supabase dashboard:
   - **Edge Functions > Secrets**: add `ANTHROPIC_API_KEY`. Optional:
     `LABEL_MODEL` and `PRICE_MODEL` (default `claude-sonnet-5-5`).
   - **Authentication > Hooks**: add a **Before User Created** hook, type
     Postgres, function `public.hook_family_only`. Then only family emails can
     even get a code. (Without it, a stranger could make an empty account, but
     still couldn't see anything.)
   - **Authentication > Emails > SMTP Settings**: Supabase's own email only
     reaches members of your Supabase team, 2 an hour, so send through a
     mailbox on your Hostinger plan (make one like `wine@yourdomain.com` in
     hPanel > Emails): host `smtp.hostinger.com`, port `465`, that address and
     its password.
   - **Authentication > Emails > Templates**: in both **Magic Link** and
     **Confirm signup**, paste `supabase/templates/sign-in-code.html` so the
     email shows a code (a family member's first sign-in uses Confirm signup).
   - **Authentication > URL Configuration**: set Site URL to the app's
     address, `https://yourdomain.com/wine/`, and add the same address under
     Redirect URLs.
   - **Table Editor > family > Insert row** for each person: their email in
     lower case, and the name the app shows.

### 2. Hostinger

1. Turn on the domain's free SSL (**Security > SSL**).
2. **Websites > Manage > Advanced > Git**: Connect with GitHub, pick this
   repository, branch `main`, source directory `web`, root directory `public_html`.
   Deploy, and leave auto-deployment on.

Hostinger copies what's inside `web/` into `public_html`, so `web/wine/` becomes
`public_html/wine/` and the app opens at `https://yourdomain.com/wine/`. To serve
it at another path, rename the `wine` folder (and update the places that name
`web/wine/config.js`: `scripts/supabase_config.py`, the workflows and the test).

### 3. Bring the old list over (once)

If you ran the old Docker app at home, copy its bottles, scores, notes and label
photos into the new list. On that machine:

```sh
cd ~/Wine-Tracker
sudo docker compose stop      # so nothing changes mid-copy
git fetch origin
git worktree add --detach ~/wine-import origin/main
python3 ~/wine-import/scripts/import_to_supabase.py --data ~/Wine-Tracker/data
```

Don't `git pull` in the old folder: the Docker files are gone from `main`, and the
separate `~/wine-import` folder leaves the old app as it was.

It asks for a Supabase **secret** key (**Project Settings > API Keys > Secret
keys**); paste it at the prompt, where it isn't shown or saved. If an old name isn't
in the `family` table it asks who that is (for example "Josh" is "Joshua"). Then it
lists the bottles and asks before copying. It only adds, so running it again is safe.
Add `--dry-run` to only look.

Check the new list, then switch the old app off for good:

```sh
cd ~/Wine-Tracker
sudo docker compose down
git worktree remove ~/wine-import
```

`~/Wine-Tracker/data` still holds the old list and photos, so keep it as a backup
for as long as you like.

## Changing things later

- **Add a family member**: a row in the `family` table.
- **The app**: edit `web/wine/`; merging to `main` updates the site.
- **The database**: add a file to `supabase/migrations/`; the Deploy Supabase
  workflow applies it.
- **Models**: the `LABEL_MODEL` / `PRICE_MODEL` function secrets.

## Files

| Path | What |
| --- | --- |
| `web/wine/` | The app, served at `/wine/`: plain HTML, CSS and JavaScript, no build step. `web/wine/config.js` says which Supabase project. |
| `supabase/migrations/` | Tables (`family`, `bottles`, `ratings`), security rules, photo bucket, keep-alive |
| `supabase/functions/claude/` | Label reading and price lookup |
| `scripts/import_to_supabase.py` | One-time copy from the old home server |
| `scripts/supabase_config.py` | Reads `web/wine/config.js` for the workflows |
| `.github/workflows/` | Tests, Supabase deploy, daily keep-alive |

## Tests

They run on every pull request against a local Supabase, in a phone-sized
browser, with a fake Claude. To run them yourself (needs Docker and Node):

```sh
npm install --no-save playwright supabase
npx playwright install chromium
printf 'ANTHROPIC_API_KEY=test-key\nANTHROPIC_BASE_URL=http://host.docker.internal:8765\n' > supabase/functions/.env
npx supabase start
eval "$(npx supabase status -o env)"
SUPABASE_URL=$API_URL SUPABASE_PUBLISHABLE_KEY=$PUBLISHABLE_KEY SUPABASE_SECRET_KEY=$SECRET_KEY \
  sh -c 'python3 -m unittest tests/test_import.py && node --test tests/e2e.test.mjs'
```
