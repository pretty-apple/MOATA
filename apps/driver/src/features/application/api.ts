import { ApiError } from '@moata/shared';
import { getDocumentAsync } from 'expo-document-picker';
import { CameraType, launchCameraAsync, requestCameraPermissionsAsync } from 'expo-image-picker';
import { useIsFocused } from 'expo-router';
import { useCallback, useEffect, useState } from 'react';
import { Platform } from 'react-native';

import { api } from '../auth/api';
import type { Application, Kind, Vehicle } from './documents';

export type Registration = Vehicle & { registration_id: string; valid_from: string; pending_application_id: string | null };
export type Uploaded = { document_id: string; name: string; uri: string };
export type State = { application: Application | null; vehicle: Registration | null };

const MAX_BYTES = 10 * 1024 * 1024;

export function useApplication() {
  const focused = useIsFocused();
  const [state, setState] = useState<State | null>(null);
  const [error, setError] = useState('');
  const load = useCallback(async () => {
    setError('');
    try {
      const [application, vehicle] = await Promise.all([
        api.request<Application | null>('GET', '/driver/applications/current'),
        api.request<Registration | null>('GET', '/driver/vehicle-registrations/current'),
      ]);
      setState({ application, vehicle });
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '잠시 후 다시 시도해 주세요.');
    }
  }, []);
  useEffect(() => {
    if (focused) void load();
  }, [focused, load]);
  return { state, error, load };
}

async function takePhoto() {
  if (Platform.OS !== 'web' && !(await requestCameraPermissionsAsync()).granted)
    throw new ApiError(0, 'CAMERA_DENIED', '휴대폰 설정에서 카메라를 허용해 주세요.');
  const taken = await launchCameraAsync({ mediaTypes: ['images'], cameraType: CameraType.front, allowsEditing: true, aspect: [1, 1], quality: 0.7 });
  if (taken.canceled) return null;
  const { uri, mimeType, fileSize, file } = taken.assets[0];
  return { uri, name: '얼굴 사진', mimeType, size: fileSize, file };
}

async function pickFile() {
  const picked = await getDocumentAsync({ type: ['image/jpeg', 'image/png', 'application/pdf'] });
  return picked.canceled ? null : picked.assets[0];
}

export async function pickAndUpload(kind: Kind): Promise<Uploaded | null> {
  const picked = await (kind === 'DRIVER_PHOTO' ? takePhoto() : pickFile());
  if (!picked) return null;
  const { uri, name, mimeType, size, file } = picked;
  if (size && size > MAX_BYTES) throw new ApiError(413, 'FILE_TOO_LARGE', '10MB보다 작은 파일을 골라 주세요.');
  const body = new FormData();
  body.append('kind', kind);
  if (Platform.OS === 'web' && file) body.append('file', file, name);
  else body.append('file', { uri, name, type: mimeType ?? 'application/octet-stream' } as never);
  const { document_id } = await api.request<{ document_id: string }>('POST', '/driver/documents', { body });
  return { document_id, name, uri };
}
