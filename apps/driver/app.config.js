const clientId = process.env.NAVER_MAPS_CLIENT_ID;

module.exports = ({ config }) => ({
  ...config,
  plugins: [
    ...config.plugins,
    ['expo-build-properties', { android: { extraMavenRepos: ['https://repository.map.naver.com/archive/maven'] } }],
    ...(clientId ? [['@mj-studio/react-native-naver-map', { client_id: clientId }]] : []),
  ],
});
