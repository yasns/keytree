# Keytree guide for subsystem experts

This guide shows you how to find, edit and commit configuration keys in Keytree. If you want to know how the system itself is run and configured, see [maintainers.md](maintainers.md).

## Concepts

- A **subsystem** is a part of the trigger that owns its configuration, such as uGT or CaloL2. The top-level trees, CMS (`cms_run`) and L1 + HLT (`l1_hlt`), are subsystems too.
- A **namespace** is a slot inside a subsystem, such as `ugt/algo` or `ugt/rs_mp7`. It comes in two kinds:
  - A **leaf** holds a document: YAML, XML or plain text.
  - A **bundle**, such as `ugt/conf`, holds no document of its own. It is a set of named slots (*aliases*), each pointing at a key in a child namespace, which can live in another subsystem. `l1_trg/conf`, for example, points at every subsystem's `conf`.
- A **mode** is a named line of versions inside a namespace, such as `ugt/conf/pp`. Every namespace starts with a `default` mode.
- A **key** is one version of a mode, written `subsystem/namespace/mode/vN`, for example `ugt/conf/pp/v3`. Once committed, a key never changes; editing it creates the next version.

Nothing is ever deleted. Instead, you **archive** a mode or **decommission** a key, and both can be undone.

## Getting write access

Anyone with a CERN account can log in and read everything. To edit a subsystem, you need to be a member of its group, for example `keytree-ugt`. Membership gives you the `keytree_<subsystem>_expert` role and also subscribes you to that subsystem's commit emails.

To be added to a group, write to **keytree-admins@cern.ch**. Once you're in, log out and back in to pick up the new role. You can check your roles in the Account menu (your initials, at the bottom of the left rail).

Without the right role, keys open read-only with the banner *"You do not have sufficient rights to edit this key."*

## Finding keys

Home and the left rail both lead to **Browse Keys**, **Search** and **View Pending Changes**.

To browse, pick a **Subsystem** (the list is split into *Top-level* and *L1 Subsystems*), optionally jump to a category with the **Go to:** chips, and open a namespace from the tree.

The mode panel lists the namespace's modes. You can narrow it with the **Active / Archived / All** filter or the *Search modes...* box. The version dropdown marks which version is `latest`, `decommissioned` or `pending`, and the ⋮ menu's **Get Info** shows who created the mode and why.

**Search** finds **Keys** by label (e.g. `ugt/conf/pp/v92`) or by **Content**, meaning text inside payloads.

Every view has a URL you can share:

| URL | Opens |
|---|---|
| `/<subsystem>/<namespace>/<mode>/v<N>` | That version. Leave out the version for the latest |
| `/<subsystem>/<namespace>/<mode>/pending` | Your saved but uncommitted version |
| `.../v<N>?diff=<mode>/v<M>` | A comparison |

## Editing

Editing happens in two steps. **Save** puts your edit into your personal set of pending changes; nobody else sees it, and it isn't a key yet. **Commit** then turns all your pending changes into new key versions at once. You can have one pending version per mode.

### Leaf keys (YAML / text)

1. Open the key and edit it. To replace the whole content from a file, use ⋮ → **Import YAML File...**; **Export to YAML File** downloads it.
2. Keep an eye on the format chip in the toolbar. For YAML, a green check means *No validation problems* and a red icon means there are problems: hover over it to list them, or click it to jump to the first one. XML and text are *Not validated*.
3. Click **Save** and enter a comment. The comment is required and becomes the key's commit message.

The validation result is saved with the key:

| Status | Meaning |
|---|---|
| `passed` | YAML with no problems |
| `failed` | YAML with at least one error or warning. You can still commit it, but you'll have to confirm with **Accept Risk & Commit** |
| `skipped` | Not checked: non-YAML content, bundle edits and external values |

### Bundle keys

A bundle opens as columns, with one row per alias.

- To choose a child, pick a key from the row's dropdown (`sub/ns/mode/vN`), or pick **None** to empty the slot. Archived modes and decommissioned keys are hidden unless the slot already uses them.
- When a child has moved on, *"A newer version is available"* offers **Update to vN**.
- Click a row to open the child as the next column. Leaf children open in an editor on the right.
- When you edit a child inside a bundle you can also edit, **Save & Queue** saves the child and points the parent at the new version. The parent still needs its own **Save**.
- Slots tagged `external` are a dropdown of values owned by other systems, such as HLT keys, run keys or the clock source. These lists are placeholders for now, and a slot without one only offers `dummy`.

### Committing

Open **Pending Changes**; the left rail shows how many you have. Each change shows its path, the version change, your comment and `+/-` line counts, plus *Validation failed* with **View problems** if the check failed.

Click a change to compare it with its base, use the pencil to edit it again, or **Discard this edit**. **Discard All** throws everything away.

**Commit** writes all your changes at once, after showing a summary of what will be written and to which subsystems. A commit can't be undone, only superseded by newer versions.

### When someone else committed first

If another expert committed a new version of a mode you have pending, your commit is rejected and **Conflicting changes detected** opens. You can:

- compare **Yours** and **Theirs** side by side with **Compare**;
- **Rebase only**, which moves your pending changes on top of their versions without committing, so you can review them first;
- **Rebase & Commit**, which does the same and commits straight away;
- **Cancel** and leave everything as it is.

Rebasing **keeps your content exactly as it is; it doesn't merge**. Anything they changed that your version doesn't include will be lost in the next version, unless you copy it in before committing.

## Comparing versions

⋮ → **Compare with...** compares the open key with any mode or version in the same namespace, including `pending`. The toolbar then offers **Edit A**, **Swap Sides**, **Edit B** and **Exit Comparison**. Leaf keys show a side-by-side text diff. Bundles show two linked column trees; click a leaf to see its text diff.

## Modes and key lifecycle

You'll find all of these in the key's ⋮ menu, and archiving is in the mode panel's ⋮ menu too. Like edits, they are **staged** and only take effect when you commit.

| Action | What it does |
|---|---|
| **Fork to New Mode...** | Creates a new mode from this key, unsaved edits included. You give it a name and a description. **This is the only way to create a mode** |
| **Copy to Existing Mode...** | Stages this content as the next version of another mode in the same namespace |
| **Restore as Latest Version...** | Stages an old version as the mode's next version |
| **Archive / Unarchive Mode**, **Decommission / Recommission Key** | Retires a whole mode or a single version, or undoes it. See [Archive or decommission?](#archive-or-decommission) |

### Archive or decommission?

Both retire something without deleting it, and both can be undone.

| | Archive | Decommission |
|---|---|---|
| Applies to | A whole **mode**, with all its versions | A single **key** version |
| Use it when | The mode is no longer maintained, e.g. an obsolete run mode | This one version must not be used, e.g. it turned out to be broken |
| Editing | The mode becomes read-only: no new versions | Still editable. Saving creates a new version, e.g. to fix what was broken, while the decommissioned one stays decommissioned |
| Fork / copy from it | **Allowed**: forking is how you carry an archived mode's content forward | **Allowed** |
| In bundle dropdowns | Its keys are hidden, and new bundle versions can't use them | It is hidden, and new bundle versions can't use it |
| Bundles that already include it | Unchanged, but a yellow alert lists the retired child | Same |
| In the mode list | Moves from *Active* to *Archived* | The version is marked `decommissioned` |
| Undo | **Unarchive Mode** | **Recommission Key** |

A bundle that includes a retired child can't be saved again until you point that slot at another key.

### Why is it read-only?

The banner tells you why:
- *This key version was not found.*
- *This mode is archived.* Unarchive it, or copy its content somewhere else.
- *You do not have sufficient rights to edit this key.* See [Getting write access](#getting-write-access).

## Notification emails

Every commit sends **one email per subsystem it touched**, to that subsystem's groups and to `keytree-admins`. The email names the author and time, and lists each change with its comment, line counts and a link to the key or diff.

To start or stop receiving these emails, ask keytree-admins@cern.ch to add you to or remove you from the subsystem's group.
