// RE-11: named accounts. The console sees names and header names, never values.
import { useState } from "react";
import type React from "react";
import { jsonRequest, postJson } from "../api";
import { useWorkspaceData } from "../ui";

export type HttpAccount = {
  name: string;
  header_names: string[];
  source: string;
  created_by: string;
  created_at: string;
};

export function useAccounts(arenaId: string) {
  const api = `/api/console/arenas/${encodeURIComponent(arenaId)}/http/accounts`;
  const { value, refresh } = useWorkspaceData<{ accounts: HttpAccount[] }>(api);
  return { api, list: value?.accounts ?? [], refresh };
}
export type Accounts = ReturnType<typeof useAccounts>;

/** Save who a recorded request was sent as: its credentials and the cookies it got. */
export function SaveAccount({
  accounts,
  digest,
}: {
  accounts: Accounts;
  digest: string;
}) {
  const [open, setOpen] = useState(false);
  const [message, setMessage] = useState("");
  async function save(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const name = String(new FormData(event.currentTarget).get("name")).trim();
    try {
      await postJson(accounts.api, { name, from_digest: digest });
      accounts.refresh();
      setOpen(false);
      setMessage(`Saved as ${name}.`);
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : "Not saved");
    }
  }
  return (
    <div className="http-save-account">
      {open ? (
        <form onSubmit={(event) => void save(event)}>
          <label>
            Account name
            <input name="name" required maxLength={64} autoFocus />
          </label>
          <button className="button button-outline">Save</button>
          <button
            type="button"
            className="link-button"
            onClick={() => setOpen(false)}
          >
            Cancel
          </button>
        </form>
      ) : (
        <button
          type="button"
          className="link-button"
          onClick={() => {
            setMessage("");
            setOpen(true);
          }}
        >
          Save its login as an account
        </button>
      )}
      {message && <span role="status">{message}</span>}
    </div>
  );
}

export function AccountList({ accounts }: { accounts: Accounts }) {
  const [message, setMessage] = useState("");
  async function add(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const headers: Record<string, string> = {};
    for (const line of String(data.get("headers")).split("\n")) {
      if (!line.trim()) continue;
      const at = line.indexOf(":");
      if (at < 1) {
        setMessage("Write each header as Name: value.");
        return;
      }
      headers[line.slice(0, at).trim()] = line.slice(at + 1).trim();
    }
    try {
      await postJson(accounts.api, {
        name: String(data.get("name")).trim(),
        headers,
      });
      form.reset();
      setMessage("Saved. Its values are not shown again.");
      accounts.refresh();
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : "Not saved");
    }
  }
  async function remove(name: string) {
    try {
      await jsonRequest(
        "DELETE",
        `${accounts.api}/${encodeURIComponent(name)}`,
      );
      setMessage(`Deleted ${name}.`);
      accounts.refresh();
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : "Not deleted");
    }
  }
  return (
    <details className="http-accounts">
      <summary>Accounts ({accounts.list.length})</summary>
      <p>
        Values are encrypted on the server and deleted with the arena. You can
        also save one from a recorded login.
      </p>
      {accounts.list.length > 0 && (
        <ul>
          {accounts.list.map((account) => (
            <li key={account.name}>
              <b>{account.name}</b>
              <span>{account.header_names.join(", ")}</span>
              <button
                type="button"
                className="link-button"
                aria-label={`Delete account ${account.name}`}
                onClick={() => void remove(account.name)}
              >
                Delete
              </button>
            </li>
          ))}
        </ul>
      )}
      <form className="http-form" onSubmit={(event) => void add(event)}>
        <label>
          Name
          <input name="name" required maxLength={64} />
        </label>
        <label>
          Headers that identify it
          <textarea
            name="headers"
            required
            rows={2}
            spellCheck={false}
            autoComplete="off"
            placeholder="Cookie: session=…"
          />
        </label>
        <button className="button button-outline">Save account</button>
      </form>
      {message && <p role="status">{message}</p>}
    </details>
  );
}
