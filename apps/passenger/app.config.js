const sumo = process.env.EXPO_PUBLIC_SUMO === '1';
const clientId = process.env.NAVER_MAPS_CLIENT_ID;

module.exports = ({ config }) => ({
  ...config,
  extra: { ...config.extra, ...(sumo && { sumoMapId: clientId }) },
  android: { ...config.android, googleServicesFile: process.env.GOOGLE_SERVICES_JSON },
  plugins: [
    ...config.plugins,
    ['expo-build-properties', { android: { ...(sumo && { usesCleartextTraffic: true }), extraMavenRepos: ['https://repository.map.naver.com/archive/maven'] } }],
    ...(clientId ? [['@mj-studio/react-native-naver-map', { client_id: clientId }]] : []),
  ],
});
