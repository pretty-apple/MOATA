// 브라우저로 화면을 볼 때 /api 요청을 로컬 서버로 넘긴다. 서버가 다른 주소의 호출을 막기 때문이다. 앱을 빌드할 때는 쓰이지 않는다.
const http = require('node:http');
const { getDefaultConfig } = require('expo/metro-config');

module.exports = (appRoot) => {
  const config = getDefaultConfig(appRoot);
  config.server.enhanceMiddleware = (metro) => (req, res, next) => {
    if (!req.url.startsWith('/api/')) return metro(req, res, next);
    const proxied = http.request({ host: '127.0.0.1', port: process.env.API_PORT || 8000, path: req.url, method: req.method, headers: req.headers }, (answer) => {
      res.writeHead(answer.statusCode, answer.headers);
      answer.pipe(res);
    });
    proxied.on('error', () => res.writeHead(502).end());
    req.pipe(proxied);
  };
  return config;
};
