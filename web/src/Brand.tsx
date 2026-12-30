import symbol from './assets/symbol.svg'
import word from './assets/word.svg'

export default function Brand() {
  return (
    <p className="brand" role="img" aria-label="모아타">
      <img src={symbol} alt="" width="25" height="20" />
      <img src={word} alt="" width="50" height="16" />
    </p>
  )
}
