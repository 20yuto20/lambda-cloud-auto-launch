# auto_launch.py — Lambda Labs GPU auto-launcher

Polls Lambda Labs' API for GPU availability. When a target GPU (A100 or H100 by default) becomes available, it:

1. Sends a Gmail notification
2. Launches the instance automatically via the Lambda Cloud API
3. Waits for the instance to become active
4. SSHes in and runs the project setup end-to-end:
   - `git clone <your repo>`
   - `bash experiment/runners/lambda/setup.sh` (Docker + NVIDIA toolkit + image build)
   - Writes `.env` with your secrets
   - `make prepare-data DATA_URL=...`
5. Sends a completion notification

After it finishes, the instance is ready for `make train-lambda EXP=baseline`.

---

## One-time setup

### 1. Install dependencies

```bash
pip install requests python-dotenv
```

### 2. Create a Lambda SSH key (if you don't have one)

```bash
ssh-keygen -t ed25519 -f ~/.ssh/lambda_key -C "lambda"
```

Upload the public key (`~/.ssh/lambda_key.pub`) to Lambda:
- https://cloud.lambda.ai/ssh-keys → Add SSH key
- Give it a name (e.g., `my-lambda-key`). Remember this name.

### 3. Get a Lambda API key

https://cloud.lambda.ai/api-keys → Generate API Key

### 4. Create a Gmail App Password (for notifications)

https://support.google.com/accounts/answer/185833

Your regular Gmail password will NOT work because of 2FA.

### 5. Fill in `.env`

Copy `.env.auto_launch.example` to `.env` and fill in:

```
LAMBDA_API_KEY=secret...
LAMBDA_SSH_KEY_NAME=my-lambda-key
LAMBDA_SSH_PRIVATE_KEY_PATH=~/.ssh/lambda_key
GIT_REPO_URL=https://github.com/you/epinu-rfdetr-training.git
DATA_URL=https://app.roboflow.com/ds/xxx?key=yyy
ROBOFLOW_API_KEY=...
WANDB_API_KEY=...
GMAIL_USER=you@gmail.com
GMAIL_APP_PASSWORD=xxxxxxxxxxxxxxxx
```

---

## Usage

```bash
# Run with defaults (30s poll, A100/H100 1x)
python auto_launch.py

# Poll every 10 seconds
python auto_launch.py --poll 10

# Dry-run: detect + notify only (useful to test Gmail setup)
python auto_launch.py --dry-run

# Launch but skip the SSH automation (just notify and launch)
python auto_launch.py --no-auto-setup

# Give the instance a specific hostname
python auto_launch.py --hostname epinu-rfdetr-01
```

The script exits immediately after a successful launch. Run it again if you want to launch another instance.

---

## What gets done on the instance

In order:

```bash
git clone <GIT_REPO_URL> epinu-rfdetr-training
cd epinu-rfdetr-training
# .env is written with your keys
bash experiment/runners/lambda/setup.sh
make prepare-data DATA_URL="..."
```

**Note:** the script does NOT kick off training. After it finishes, SSH in and run:

```bash
ssh -i ~/.ssh/lambda_key ubuntu@<ip>
cd epinu-rfdetr-training
make train-lambda EXP=baseline
```

This is intentional — you probably want to inspect the class distribution report before committing to a multi-hour training run.

If you want to fully automate training too, add one more command in `auto_launch.py`'s `commands` list.

---

## Common issues

**"Launch failed: 403 insufficient-capacity-for-region"**
The GPU was snapped up by another user between your availability check and the launch call. The script will print the error and retry on the next poll cycle if you're still in the loop.

**"SSH unreachable"**
Wait ~60 more seconds; the VM may still be booting. Re-run with `--no-auto-setup` and complete the setup manually.

**Gmail not sending**
You need an **App Password**, not your regular password. 2-factor auth must be enabled on the Google account first.

**"ssh_key_names" rejected**
The SSH key name must exist in Lambda (https://cloud.lambda.ai/ssh-keys). Names are case-sensitive.

---

## What this does NOT handle

- **Terminating the instance** — you must do that manually to stop billing
- **Resuming interrupted training** — out of scope
- **Multi-instance orchestration** — one instance at a time

For safety, add a budget alert in Lambda and set a personal "max hours" guard.
