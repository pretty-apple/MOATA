import { FontDisplay, loadAsync } from 'expo-font';

void loadAsync([{
  fontFamily: 'SUIT',
  fontDefinitions: [
    { path: require('../assets/fonts/SUIT-Medium.otf'), weight: 500, display: FontDisplay.SWAP },
    { path: require('../assets/fonts/SUIT-SemiBold.otf'), weight: 600, display: FontDisplay.SWAP },
    { path: require('../assets/fonts/SUIT-Bold.otf'), weight: 700, display: FontDisplay.SWAP },
    { path: require('../assets/fonts/SUIT-ExtraBold.otf'), weight: 800, display: FontDisplay.SWAP },
  ],
}]).catch(() => {});
