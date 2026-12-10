// One-time invite and email sign-in links. The secret stays in the URL fragment, so it never
// reaches server logs, and nothing is used until the person presses Continue.
(() => {
  const $ = id => document.getElementById(id);
  const match = /^#(invite|email)=([A-Za-z0-9_-]{43})(?:\.(\d{6}))?$/.exec(location.hash);
  history.replaceState(null, '', '/welcome');
  const post = async (path, body) => {
    const response = await fetch(path, {method: 'POST', cache: 'no-store', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    let data = {}; try { data = await response.json(); } catch (error) {}
    if (!response.ok) { const error = new Error(data.error || 'Could not reach the event. Try again.'); error.status = response.status; throw error; }
    return data;
  };
  const signedIn = () => {
    try {
      sessionStorage.removeItem('kevenos:profile-token');
      sessionStorage.removeItem('kevenos:profile-context');
      localStorage.setItem('kevenos:access-event', Date.now() + ':' + Math.random());
    } catch (error) {}
    location.replace('/home#passkeys');
  };
  const failed = error => { $('welcome-error').textContent = error.status ? error.message : 'Could not reach the event. Try again.'; };
  if (!match || (match[1] === 'email') !== Boolean(match[3])) {
    $('welcome-status').textContent = 'This link is incomplete. Open the latest link from your email, or ask the event Admin for a new one.';
    return;
  }
  const [, kind, secret, code] = match;
  if (kind === 'email') {
    $('welcome-title').textContent = 'Sign in';
    $('welcome-status').textContent = '';
    $('welcome-email').hidden = false;
    $('welcome-email').onsubmit = async event => {
      event.preventDefault(); $('welcome-error').textContent = '';
      try { await post('/api/access/email/verify', {flow: secret, code}); signedIn(); } catch (error) { failed(error); }
    };
    return;
  }
  post('/api/access/invite/peek', {token: secret}).then(invite => {
    $('welcome-title').textContent = 'Welcome, ' + invite.label;
    $('welcome-status').textContent = '';
    $('welcome-roles').textContent = 'You are invited to: ' + invite.roles.join(', ') + '.';
    $('welcome-invite').hidden = false;
  }).catch(error => { $('welcome-status').textContent = ''; failed(error); });
  $('welcome-invite').onsubmit = async event => {
    event.preventDefault(); $('welcome-error').textContent = ''; $('welcome-accept').disabled = true;
    const password = $('welcome-password').value;
    try { await post('/api/access/invite/accept', {token: secret, ...(password ? {password} : {})}); signedIn(); }
    catch (error) { failed(error); }
    finally { $('welcome-accept').disabled = false; }
  };
})();
