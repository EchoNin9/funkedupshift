(function () {
  var poolId = window.COGNITO_USER_POOL_ID;
  var clientId = window.COGNITO_CLIENT_ID;
  var currentUser = null;
  var currentSession = null;

  if (!poolId || !clientId) {
    console.warn('Cognito config not set');
    return;
  }

  // Use Amazon Cognito Identity SDK from CDN
  var CognitoUserPool = window.AmazonCognitoIdentity.CognitoUserPool;
  var CognitoUser = window.AmazonCognitoIdentity.CognitoUser;
  var AuthenticationDetails = window.AmazonCognitoIdentity.AuthenticationDetails;
  var CognitoUserAttribute = window.AmazonCognitoIdentity.CognitoUserAttribute;

  var poolData = {
    UserPoolId: poolId,
    ClientId: clientId
  };
  var userPool = new CognitoUserPool(poolData);

  function getCurrentUser() {
    return userPool.getCurrentUser();
  }

  // --- Sign in with Google (Cognito hosted UI, authorization code + PKCE) ---
  // Config comes from config.js: COGNITO_DOMAIN is the full hosted-UI origin
  // (https://<prefix>.auth.<region>.amazoncognito.com), GOOGLE_SSO_ENABLED a bool.
  var OAUTH_STATE_KEY = 'fus_oauth_state';
  var OAUTH_VERIFIER_KEY = 'fus_oauth_verifier';
  var OAUTH_RETURN_KEY = 'fus_oauth_return_to';

  function cognitoDomain() {
    return String(window.COGNITO_DOMAIN || '').replace(/\/+$/, '');
  }

  function oauthRedirectUri() {
    return window.location.origin + '/auth/callback';
  }

  // Only same-origin relative paths ("/x"), never "//host" or "/\host".
  function safeReturnTo(p) {
    if (typeof p !== 'string' || p.charAt(0) !== '/') return '/';
    if (p.charAt(1) === '/' || p.charAt(1) === '\\') return '/';
    return p;
  }

  function base64UrlEncode(bytes) {
    var bin = '';
    for (var i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }

  function randomString(byteLength) {
    var bytes = new Uint8Array(byteLength);
    window.crypto.getRandomValues(bytes);
    return base64UrlEncode(bytes);
  }

  function pkceChallenge(verifier) {
    return window.crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier)).then(function (buf) {
      return base64UrlEncode(new Uint8Array(buf));
    });
  }

  function decodeJwtPayload(token) {
    var part = String(token || '').split('.')[1] || '';
    var b64 = part.replace(/-/g, '+').replace(/_/g, '/');
    while (b64.length % 4) b64 += '=';
    var bin = atob(b64);
    var bytes = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return JSON.parse(new TextDecoder().decode(bytes));
  }

  // True when the cached ID token came from a federated IdP (has `identities`).
  function isFederatedSession(user) {
    try {
      var key = 'CognitoIdentityServiceProvider.' + clientId + '.' + user.getUsername() + '.idToken';
      var idToken = user.storage && user.storage.getItem(key);
      if (!idToken) return false;
      var claims = decodeJwtPayload(idToken);
      return !!(claims && claims.identities);
    } catch (e) {
      return false;
    }
  }

  function isGoogleSsoEnabled() {
    return !!(window.GOOGLE_SSO_ENABLED && cognitoDomain());
  }

  function signInWithGoogle(returnTo) {
    if (!isGoogleSsoEnabled()) {
      return Promise.reject(new Error('Google sign-in is not configured'));
    }
    var state = randomString(24);
    var verifier = randomString(48);
    return pkceChallenge(verifier).then(function (challenge) {
      sessionStorage.setItem(OAUTH_STATE_KEY, state);
      sessionStorage.setItem(OAUTH_VERIFIER_KEY, verifier);
      sessionStorage.setItem(OAUTH_RETURN_KEY, safeReturnTo(returnTo));
      var params = [
        ['identity_provider', 'Google'],
        ['response_type', 'code'],
        ['client_id', clientId],
        ['redirect_uri', oauthRedirectUri()],
        ['scope', 'openid email profile'],
        ['state', state],
        ['code_challenge', challenge],
        ['code_challenge_method', 'S256']
      ].map(function (kv) {
        return kv[0] + '=' + encodeURIComponent(kv[1]).replace(/%20/g, '+');
      }).join('&');
      window.location.assign(cognitoDomain() + '/oauth2/authorize?' + params);
    });
  }

  function handleOAuthCallback() {
    var query = new URLSearchParams(window.location.search);
    var expectedState = sessionStorage.getItem(OAUTH_STATE_KEY);
    var verifier = sessionStorage.getItem(OAUTH_VERIFIER_KEY);
    var returnTo = safeReturnTo(sessionStorage.getItem(OAUTH_RETURN_KEY) || '/');
    // One-time values: clear them whatever happens next.
    sessionStorage.removeItem(OAUTH_STATE_KEY);
    sessionStorage.removeItem(OAUTH_VERIFIER_KEY);
    sessionStorage.removeItem(OAUTH_RETURN_KEY);

    if (query.get('error')) {
      return Promise.reject(new Error(query.get('error_description') || query.get('error')));
    }
    var code = query.get('code');
    if (!code) return Promise.reject(new Error('Missing authorization code.'));
    if (!expectedState || !verifier || query.get('state') !== expectedState) {
      return Promise.reject(new Error('Sign-in state did not match. Please try again.'));
    }
    if (!cognitoDomain()) return Promise.reject(new Error('Google sign-in is not configured'));

    var body = new URLSearchParams();
    body.set('grant_type', 'authorization_code');
    body.set('client_id', clientId);
    body.set('code', code);
    body.set('redirect_uri', oauthRedirectUri());
    body.set('code_verifier', verifier);

    return fetch(cognitoDomain() + '/oauth2/token', {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body: body.toString()
    }).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (data) {
        if (!resp.ok || !data.id_token || !data.access_token) {
          throw new Error(data.error_description || data.error || 'Token exchange failed.');
        }
        return data;
      });
    }).then(function (data) {
      var AC = window.AmazonCognitoIdentity;
      var session = new AC.CognitoUserSession({
        IdToken: new AC.CognitoIdToken({ IdToken: data.id_token }),
        AccessToken: new AC.CognitoAccessToken({ AccessToken: data.access_token }),
        RefreshToken: new AC.CognitoRefreshToken({ RefreshToken: data.refresh_token || '' })
      });
      var claims = decodeJwtPayload(data.id_token);
      var username = claims['cognito:username'] || decodeJwtPayload(data.access_token).username;
      if (!username) throw new Error('Token is missing the Cognito username.');
      var user = new CognitoUser({ Username: username, Pool: userPool });
      // Writes the standard amazon-cognito-identity-js localStorage keys
      // (incl. LastAuthUser), so the normal getSession/refresh path picks it up.
      user.setSignInUserSession(session);
      return { returnTo: returnTo };
    });
  }

  function getSession(callback) {
    var user = getCurrentUser();
    if (!user) {
      callback(null);
      return;
    }
    user.getSession(function (err, session) {
      if (err) {
        callback(null);
        return;
      }
      callback(session);
    });
  }

  window.auth = {
    isGoogleSsoEnabled: isGoogleSsoEnabled,
    signInWithGoogle: signInWithGoogle,
    handleOAuthCallback: handleOAuthCallback,

    signUp: function (email, password, callback) {
      var attributeList = [
        new CognitoUserAttribute({ Name: 'email', Value: email })
      ];
      userPool.signUp(email, password, attributeList, null, function (err, result) {
        if (err) {
          callback(err);
          return;
        }
        callback(null, result);
      });
    },

    signIn: function (email, password, callback) {
      var authenticationDetails = new AuthenticationDetails({
        Username: email,
        Password: password
      });
      var cognitoUser = new CognitoUser({
        Username: email,
        Pool: userPool
      });
      cognitoUser.authenticateUser(authenticationDetails, {
        onSuccess: function (result) {
          callback(null, result);
        },
        onFailure: function (err) {
          callback(err);
        }
      });
    },

    signOut: function () {
      var user = getCurrentUser();
      var federated = user ? isFederatedSession(user) : false;
      if (user) {
        user.signOut();
      }
      currentUser = null;
      currentSession = null;
      // Hosted-UI (Google) sessions: local tokens are cleared above; also end
      // the Cognito hosted-UI session so the next "Sign in with Google" can't
      // silently reuse it. Password sessions never get here.
      // Returns true when it is navigating away, so callers must not issue
      // their own redirect afterwards (that would cancel the /logout hop).
      if (federated && isGoogleSsoEnabled()) {
        window.location.assign(cognitoDomain() + '/logout?client_id=' + encodeURIComponent(clientId) +
          '&logout_uri=' + encodeURIComponent(window.location.origin + '/auth'));
        return true;
      }
      return false;
    },

    getAccessToken: function (callback) {
      getSession(function (session) {
        if (!session || !session.isValid()) {
          callback(null);
          return;
        }
        callback(session.getIdToken().getJwtToken());
      });
    },

    isAuthenticated: function (callback) {
      getSession(function (session) {
        callback(session !== null && session.isValid());
      });
    },

    getCurrentUserEmail: function (callback) {
      var user = getCurrentUser();
      if (!user) {
        callback(null);
        return;
      }
      user.getSession(function (err, session) {
        if (err || !session) {
          callback(null);
          return;
        }
        user.getUserAttributes(function (err, attributes) {
          if (err) {
            // Hosted-UI (Google) sessions lack the aws.cognito.signin.user.admin
            // scope GetUser needs; the ID token still carries the email.
            var payload = session.getIdToken && session.getIdToken().payload;
            callback(payload && payload.email ? payload.email : null);
            return;
          }
          var email = attributes.find(function (attr) { return attr.Name === 'email'; });
          callback(email ? email.Value : null);
        });
      });
    },

    changePassword: function (oldPassword, newPassword, callback) {
      var user = getCurrentUser();
      if (!user) {
        callback(new Error('Not signed in'));
        return;
      }
      user.getSession(function (err, session) {
        if (err || !session || !session.isValid()) {
          callback(new Error('Session expired. Please sign in again.'));
          return;
        }
        user.changePassword(oldPassword, newPassword, function (err, result) {
          if (err) {
            callback(err);
            return;
          }
          callback(null, result);
        });
      });
    },

    forgotPassword: function (email, callback) {
      var cognitoUser = new CognitoUser({
        Username: email,
        Pool: userPool
      });
      cognitoUser.forgotPassword({
        onSuccess: function (result) {
          callback(null, result);
        },
        onFailure: function (err) {
          callback(err);
        }
      });
    },

    confirmForgotPassword: function (email, code, newPassword, callback) {
      var cognitoUser = new CognitoUser({
        Username: email,
        Pool: userPool
      });
      cognitoUser.confirmPassword(code, newPassword, {
        onSuccess: function () {
          callback(null);
        },
        onFailure: function (err) {
          callback(err);
        }
      });
    }
  };
})();
