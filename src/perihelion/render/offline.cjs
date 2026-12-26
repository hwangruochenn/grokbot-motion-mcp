const fs = require('node:fs')
const path = require('node:path')
const {spawn} = require('node:child_process')
const {once} = require('node:events')
const [base, chrome, count, output] = process.argv.slice(2)
const puppeteer = require(path.join(base,'node_modules','puppeteer-core'))
async function main(){
  const browser = await puppeteer.launch({executablePath:chrome,dumpio:true,userDataDir:path.resolve("../browser"),pipe:false,headless:true,
    args:['--disable-background-networking','--disable-component-update','--disable-sync',
          '--disable-extensions','--host-resolver-rules=MAP * ~NOTFOUND','--no-first-run']})
  let encoder
  try {
    const page=await browser.newPage()
    await page.setViewport({width:960,height:540,deviceScaleFactor:2})
    await page.setOfflineMode(true)
    await page.setRequestInterception(true)
    page.on('request', req=>req.abort())
    page.on('popup', popup=>popup.close())
    let error
    page.on('pageerror', e=>{error=e})
    const html=fs.readFileSync('index.html','utf8').replace('<script src="./gsap.min.js"></script>',()=>'<script>'+fs.readFileSync('gsap.min.js','utf8')+'</script>')
    await page.setContent(html,{waitUntil:'load'})
    if(error)throw error
    encoder=spawn('ffmpeg',['-v','error','-f','image2pipe','-framerate','30','-vcodec','mjpeg','-i','pipe:0','-an','-c:v','libx264','-crf','17','-preset','veryfast','-pix_fmt','yuv420p','-movflags','+faststart',output],{stdio:['pipe','inherit','inherit']})
    const closed=once(encoder,'close')
    encoder.stdin.on('error',e=>{error=e})
    for(let i=0;i<Number(count);i++){
      if(error)throw error
      // GSAP timelines are thenable. A paused timeline never resolves.
      await page.evaluate(t => { window.__timelines.main.seek(t, false) }, i / 30)
      const buf=await page.screenshot({type:'jpeg',quality:94,optimizeForSpeed:true})
      if(!encoder.stdin.write(buf))await once(encoder.stdin,'drain')
      if(i%30===0)console.log('frame',i,count)
    }
    encoder.stdin.end()
    if((await closed)[0]!==0)throw Error('ffmpeg failed')
  }finally{
    if(encoder&&encoder.exitCode===null)encoder.kill()
    await browser.close()
  }
}
main().catch(e=>{console.error(e);process.exitCode=1})

