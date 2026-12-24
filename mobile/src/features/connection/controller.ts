import { MAX_CREDENTIAL_HEADER_BYTES, parseCredential, type CredentialMode } from '../../core/credential';
import { errorText, UserError } from '../../core/errors';
import { normalizeEndpoint } from '../../core/url';
import type { Platform } from '../../platform/types';
import type { ProfileStore } from '../../session/profiles';
import type { SessionManager } from '../../session/session';
import type { SettingsStore } from '../../session/settings';

export interface ConnectForm {
  profileId?: string | undefined; name: string; url: string; allowInsecureHttp: boolean; mode: CredentialMode; credential: string; requireAuthentication: boolean;
}
export const CLEARTEXT_BLOCKED = 'This build permits HTTPS only. Unencrypted HTTP needs Expo Go or a build made with TESSERA_MOBILE_ALLOW_CLEARTEXT=1.';

export function createConnectionController(deps: { platform: Platform; profiles: ProfileStore; settings: SettingsStore; session: SessionManager }) {
  const { platform, profiles, settings, session } = deps;
  const remember = (lastProfileId: string) => settings.update({ lastProfileId }).catch(() => {});

  return {
    cleartextBuild: platform.build.cleartextBuild,
    canAuthenticate: () => platform.secure.canAuthenticate(),
    pickHeader: () => platform.pickTextFile(MAX_CREDENTIAL_HEADER_BYTES),

    async connect(form: ConnectForm): Promise<void> {
      const status = await session.connect({ ...form, token: parseCredential(form.mode, form.credential) });
      await remember(status.profileId);
    },
    /** Name and opt-in changes keep the token. A different address needs it entered again,
     * because a token is only ever sent to the origin it was entered for. */
    async saveWithoutCredential(form: ConnectForm): Promise<void> {
      const profile = form.profileId ? profiles.get(form.profileId) : null;
      if (!profile) throw new UserError('Enter a credential to add this connection.');
      if (normalizeEndpoint(form.url.trim(), { allowInsecureHttp: form.allowInsecureHttp }) !== profile.origin) {
        throw new UserError('The address changed. Enter the credential again for the new address.');
      }
      await profiles.rename(profile.id, form.name);
    },
    async unlock(profileId: string): Promise<void> { await session.unlock(profileId); await remember(profileId); },
    async diagnose(url: string, allowInsecureHttp: boolean): Promise<string> {
      try {
        const { reachable, status } = await session.diagnose(url, allowInsecureHttp);
        if (!reachable) return 'The server could not be reached. Check the address, that this device is on the right network or tailnet, and that the control plane is running.';
        if (status === 200) return 'The control plane is reachable. The credential was refused or belongs to another server.';
        if (status === 400) return 'The server answered 400. It may not list this hostname in --trusted-host.';
        return `A server answered with status ${status}, which is not a healthy Tessera control plane.`;
      } catch (error) { return errorText(error); }
    },
  };
}
