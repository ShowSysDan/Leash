/**
 * Access page — choose what each shared account may do in Leash.
 * The server validates and enforces everything; this only edits the form.
 */
document.addEventListener('DOMContentLoaded', () => {
  const { users, implies, groups, layouts, theaterDecides } = window.LEASH.access;
  const $ = id => document.getElementById(id);
  const form = $('ac-form');
  const list = $('ac-users');
  let current = null;   // the user being edited
  let dirty = false;

  const BADGES = {
    admin:      ['Admin',    'bg-warning text-dark'],
    full:       ['Full',     'bg-success'],
    restricted: ['Limited',  'bg-info text-dark'],
    none:       ['No access', 'bg-secondary'],
    off:        ['Sign-in off', 'bg-secondary'],
  };
  // Leash refuses any account without is_app_user, admins included. When
  // 321Theater decides, both flags hold its answer for Leash.
  const badgeOf = u => BADGES[!u.is_app_user ? 'off' : u.is_app_admin ? 'admin' : u.level];
  const REFUSED = {
    locked:       'This account is locked in 321Theater',
    pending:      'This account is waiting for approval in 321Theater',
    not_app_user: 'This account is not an App User or App Admin in 321Theater',
    no_access:    'This account is not selected for Leash in 321Theater (Settings → Connected Apps)',
  };
  const boxes = name => Array.from(form.querySelectorAll(`input[name="${name}"]`));
  const checked = name => boxes(name).filter(b => b.checked).map(b => b.value);
  const setDirty = on => { dirty = on; $('ac-dirty').style.display = on ? '' : 'none'; };

  // ── User list ───────────────────────────────────────────────────────────
  function renderUsers() {
    const q = $('ac-user-filter').value.trim().toLowerCase();
    list.textContent = '';
    users.filter(u => `${u.display_name} ${u.username}`.toLowerCase().includes(q)).forEach(u => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'list-group-item list-group-item-action d-flex align-items-center gap-2 py-2';
      if (current?.id === u.id) btn.classList.add('active');
      const name = document.createElement('span');
      name.className = 'text-truncate';
      name.textContent = u.display_name;
      const [label, cls] = badgeOf(u);
      const badge = document.createElement('span');
      badge.className = `badge ms-auto ${cls}`;
      badge.textContent = label;
      btn.append(name, badge);
      btn.addEventListener('click', () => {
        if (dirty && !confirm('Discard unsaved changes?')) return;
        select(u);
      });
      list.appendChild(btn);
    });
  }

  // ── Editor ──────────────────────────────────────────────────────────────
  function select(u) {
    current = u;
    $('ac-empty').style.display = 'none';
    form.style.display = '';
    $('ac-name').textContent = u.display_name;
    $('ac-username').textContent = u.username;
    $('ac-updated').textContent = u.updated_at
      ? `Last changed ${new Date(u.updated_at + 'Z').toLocaleString()}${u.updated_by ? ` by ${u.updated_by}` : ''}`
      : '';

    let note = '';
    if (u.deleted) note = 'This account no longer exists in the shared user directory.';
    else if (!u.is_app_user && theaterDecides) note = `${REFUSED[u.sign_in_reason] || REFUSED.no_access}, so they can't use Leash.`;
    else if (!u.is_app_user) note = 'App access is turned off for this account in the shared directory, so they can\'t use Leash.';
    else if (u.sign_in_reason === 'must_change_password') note = 'This account has a temporary password. '
      + 'They can\'t use Leash until they set a new one in 321Theater.';
    else if (u.is_app_admin) note = 'This is an administrator in the shared directory, so they have full control. '
      + 'What you set here only applies if that is taken away.';
    $('ac-note').textContent = note;
    $('ac-note').style.display = note ? '' : 'none';
    $('ac-save').disabled = u.deleted;
    $('ac-delete').style.display = u.deleted ? '' : 'none';

    boxes('level').forEach(b => { b.checked = b.value === u.level; });
    $('ac-all').checked = u.all_resources;
    ['receiver_ids', 'group_ids', 'layout_ids'].forEach(kind =>
      boxes(kind).forEach(b => { b.checked = u[kind].includes(Number(b.value)); }));
    boxes('capabilities').forEach(b => { b.checked = u.capabilities.includes(b.value); });
    setDirty(false);
    refresh();
    renderUsers();
  }

  function refresh() {
    $('ac-restricted').style.display = checked('level')[0] === 'restricted' ? '' : 'none';

    // A ticked capability brings along what it depends on.
    const needed = new Set(checked('capabilities').flatMap(c => implies[c] || []));
    boxes('capabilities').forEach(b => {
      if (needed.has(b.value)) b.checked = true;
      b.disabled = needed.has(b.value);
    });

    const all = $('ac-all').checked;
    $('ac-picks').style.display = all ? 'none' : '';
    ['receiver_ids', 'group_ids', 'layout_ids'].forEach(kind => {
      form.querySelector(`[data-count="${kind}"]`).textContent = checked(kind).length;
    });
    const reach = new Set(checked('receiver_ids').map(Number));
    checked('group_ids').forEach(id => (groups[id] || []).forEach(r => reach.add(r)));
    checked('layout_ids').forEach(id => (layouts[id] || []).forEach(r => reach.add(r)));
    const total = boxes('receiver_ids').length;
    $('ac-effective').textContent = all
      ? `Controls all ${total} receivers.`
      : `Controls ${reach.size} of ${total} receivers.`;
  }

  form.addEventListener('change', () => { setDirty(true); refresh(); });

  form.querySelectorAll('.ac-filter').forEach(input => {
    input.addEventListener('input', () => {
      const q = input.value.trim().toLowerCase();
      form.querySelectorAll(`.ac-pick-list[data-kind="${input.dataset.kind}"] .ac-pick`).forEach(row => {
        row.classList.toggle('d-none', !row.dataset.search.includes(q));
        row.classList.toggle('d-flex', row.dataset.search.includes(q));
      });
    });
    input.addEventListener('change', e => e.stopPropagation());   // filtering isn't an edit
    input.addEventListener('keydown', e => { if (e.key === 'Enter') e.preventDefault(); });
  });

  form.addEventListener('submit', async e => {
    e.preventDefault();
    const user = current;
    const ids = kind => checked(kind).map(Number);
    $('ac-save').disabled = true;
    form.inert = list.inert = true;      // nothing typed now could be saved
    try {
      const resp = await fetch(`/api/access/users/${user.id}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          level: checked('level')[0],
          capabilities: checked('capabilities'),
          all_resources: $('ac-all').checked,
          receiver_ids: ids('receiver_ids'),
          group_ids: ids('group_ids'),
          layout_ids: ids('layout_ids'),
          updated_at: user.updated_at,   // refused if it changed since we loaded it
        }),
      });
      const data = await resp.json();
      if (resp.status === 409 && data.user) {
        const shown = ['receiver_ids', 'group_ids', 'layout_ids'].every(kind =>
          data.user[kind].every(id => boxes(kind).some(b => Number(b.value) === id)));
        if (!shown) {     // grants something added after this page was loaded
          setDirty(false);
          window.Leash.toast(`${data.error} Reloading…`, 'warning');
          setTimeout(() => location.reload(), 2000);
          return;
        }
        Object.assign(user, data.user);
        select(user);
        window.Leash.toast(`${data.error} Showing the current settings.`, 'warning');
        return;
      }
      if (!resp.ok) { window.Leash.toast(data.error || 'Save failed', 'danger'); return; }
      Object.assign(user, data);
      window.Leash.toast(`Access saved for ${user.display_name}`, 'success');
      select(user);
    } catch (_e) {
      window.Leash.toast('Network error — not saved', 'danger');
    } finally {
      form.inert = list.inert = false;
      $('ac-save').disabled = !!current.deleted;
    }
  });

  $('ac-delete').addEventListener('click', async () => {
    const resp = await fetch(`/api/access/users/${current.id}`, { method: 'DELETE' });
    if (!resp.ok) { window.Leash.toast('Remove failed', 'danger'); return; }
    users.splice(users.indexOf(current), 1);
    current = null;
    setDirty(false);
    form.style.display = 'none';
    $('ac-empty').style.display = '';
    renderUsers();
  });

  window.addEventListener('beforeunload', e => { if (dirty) e.preventDefault(); });
  $('ac-user-filter').addEventListener('input', renderUsers);
  renderUsers();
});
