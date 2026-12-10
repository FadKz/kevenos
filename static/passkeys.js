// Passkey (WebAuthn) helpers. The server sends standard PublicKeyCredential JSON options.
KEV.passkeys = {
  get supported() { return !!(window.PublicKeyCredential && navigator.credentials && window.isSecureContext); },
  bytes(value) {
    const text = atob(String(value).replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(String(value).length / 4) * 4, '='));
    return Uint8Array.from(text, c => c.charCodeAt(0)).buffer;
  },
  text(buffer) {
    if (!buffer) return null;
    let out = ''; for (const b of new Uint8Array(buffer)) out += String.fromCharCode(b);
    return btoa(out).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  },
  creationOptions(json) {
    if (PublicKeyCredential.parseCreationOptionsFromJSON) return PublicKeyCredential.parseCreationOptionsFromJSON(json);
    return {...json, challenge: this.bytes(json.challenge), user: {...json.user, id: this.bytes(json.user.id)},
      excludeCredentials: (json.excludeCredentials || []).map(c => ({...c, id: this.bytes(c.id)}))};
  },
  requestOptions(json) {
    if (PublicKeyCredential.parseRequestOptionsFromJSON) return PublicKeyCredential.parseRequestOptionsFromJSON(json);
    return {...json, challenge: this.bytes(json.challenge), allowCredentials: (json.allowCredentials || []).map(c => ({...c, id: this.bytes(c.id)}))};
  },
  serialize(credential) {
    if (typeof credential.toJSON === 'function') { try { return credential.toJSON(); } catch (e) {} }
    const r = credential.response, response = {clientDataJSON: this.text(r.clientDataJSON)};
    if (r.attestationObject) {
      response.attestationObject = this.text(r.attestationObject);
      response.transports = typeof r.getTransports === 'function' ? r.getTransports() : [];
    } else {
      response.authenticatorData = this.text(r.authenticatorData);
      response.signature = this.text(r.signature);
      response.userHandle = this.text(r.userHandle);
    }
    return {id: credential.id, rawId: this.text(credential.rawId), type: credential.type, response,
      authenticatorAttachment: credential.authenticatorAttachment || null, clientExtensionResults: credential.getClientExtensionResults?.() || {}};
  },
  message(error) {
    if (error?.name === 'NotAllowedError' || error?.name === 'AbortError') return 'The passkey request was cancelled or timed out.';
    if (error?.name === 'InvalidStateError') return 'This device already holds a passkey for your account.';
    if (error?.name === 'SecurityError') return 'Passkeys need the event to open at its https:// address.';
    return error?.status ? error.message : 'Cannot reach the event. Try again.';
  },
  async signIn() {
    const start = await KEV.api('/api/access/passkeys/login/options', {body: {}});
    const credential = await navigator.credentials.get({publicKey: this.requestOptions(start.publicKey)});
    return KEV.api('/api/access/passkeys/login', {body: {ceremony: start.ceremony, credential: this.serialize(credential)}});
  },
  async add(label) {
    const start = await KEV.api('/api/access/passkeys/register/options', {body: {}});
    const credential = await navigator.credentials.create({publicKey: this.creationOptions(start.publicKey)});
    return KEV.api('/api/access/passkeys/register', {body: {ceremony: start.ceremony, credential: this.serialize(credential), label}});
  },
  list() { return KEV.api('/api/access/passkeys'); },
  manage(body) { return KEV.api('/api/access/passkeys/manage', {body}); }
};
