using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.Drawing.Text;
using System.IO;
public static class Demo {
 static Color C(string hex){return ColorTranslator.FromHtml("#"+hex);}
 static Color bg=C("F7F7F4"), ink=C("19263B"), muted=C("657186"), accent=C("6854CD"), navy=C("233347"), white=Color.White, line=C("E1E5EA"), mint=C("B8EDCF");
 static FontFamily zh=new FontFamily("Microsoft YaHei"), en=new FontFamily("Segoe UI"), mono=new FontFamily("Consolas");
 static float E(float x){x=Math.Max(0,Math.Min(1,x));return x*x*(3-2*x);}
 static float P(float t,float start,float dur){return E((t-start)/dur);}
 static float Mix(float a,float b,float p){return a+(b-a)*p;}
 static Color F(Color c,float a){return Color.FromArgb((int)(Math.Max(0,Math.Min(1,a))*c.A),c.R,c.G,c.B);}
 static GraphicsPath R(float x,float y,float w,float h,float r){var z=new GraphicsPath();float d=2*r;z.AddArc(x,y,d,d,180,90);z.AddArc(x+w-d,y,d,d,270,90);z.AddArc(x+w-d,y+h-d,d,d,0,90);z.AddArc(x,y+h-d,d,d,90,90);z.CloseFigure();return z;}
 static void Box(Graphics g,float x,float y,float w,float h,float r,Color c,float a=1){if(w<=0||h<=0||a<=0)return;using(var p=R(x,y,w,h,Math.Min(r,Math.Min(w,h)/2)))using(var b=new SolidBrush(F(c,a)))g.FillPath(b,p);}
 static void Border(Graphics g,float x,float y,float w,float h,float r,Color c,float a=1){using(var p=R(x,y,w,h,r))using(var pen=new Pen(F(c,a),1.3f))g.DrawPath(pen,p);}
 static void Dot(Graphics g,float x,float y,float size,Color c,float a=1){using(var b=new SolidBrush(F(c,a)))g.FillEllipse(b,x,y,size,size);}
 static void L(Graphics g,float x,float y,float x2,float y2,Color c,float thick=2,float a=1){using(var p=new Pen(F(c,a),thick)){p.StartCap=LineCap.Round;p.EndCap=LineCap.Round;g.DrawLine(p,x,y,x2,y2);}}
 static void T(Graphics g,string s,float x,float y,float size,Color c,float a=1,bool bold=false,FontFamily family=null){using(var f=new Font(family??zh,size,bold?FontStyle.Bold:FontStyle.Regular,GraphicsUnit.Pixel))using(var b=new SolidBrush(F(c,a)))g.DrawString(s,f,b,x,y,StringFormat.GenericTypographic);}
 static void Center(Graphics g,string s,float x,float y,float w,float size,Color c,float a=1,bool bold=false){using(var f=new Font(zh,size,bold?FontStyle.Bold:FontStyle.Regular,GraphicsUnit.Pixel))using(var b=new SolidBrush(F(c,a)))using(var fmt=new StringFormat()){fmt.Alignment=StringAlignment.Center;g.DrawString(s,f,b,new RectangleF(x,y,w,size*1.5f),fmt);}}
 static void Check(Graphics g,float x,float y,float a){Dot(g,x,y,34,ink,a);L(g,x+9,y+17,x+15,y+23,white,3,a);L(g,x+15,y+23,x+25,y+11,white,3,a);}
 static void Card(Graphics g,float x,float y,float a,bool code,float check){
  Box(g,x+2,y+7,440,180,24,Color.FromArgb(34,23,37,60),a);Box(g,x,y,440,180,24,code?navy:white,a);if(!code)Border(g,x,y,440,180,24,line,a);
  Color title=code?white:ink,sub=code?C("AAC0DD"):muted;
  Dot(g,x+23,y+20,34,code?C("44536C"):C("E9E4FF"),a);T(g,code?"</>":"文",x+28,y+25,code?16:19,code?mint:accent,a,true,code?mono:zh);
  T(g,code?"编写代码":"修改文档",x+69,y+18,25,title,a,true);T(g,code?"CODE ASSIST":"DOCUMENT ASSIST",x+70,y+49,11,sub,a,true,en);
  L(g,x+24,y+73,x+416,y+73,code?C("42526E"):line,1.2f,a);
  if(code){T(g,"01",x+25,y+90,15,sub,a,false,mono);T(g,"def build_workflow():",x+60,y+90,21,mint,a,false,mono);T(g,"02",x+25,y+120,15,sub,a,false,mono);T(g,"    return task.run()",x+60,y+120,20,white,a,false,mono);T(g,"03",x+25,y+146,15,sub,a,false,mono);T(g,"# ready to execute",x+60,y+146,17,sub,a,false,mono);}
  else{T(g,"项目提案 · 已优化",x+26,y+89,20,ink,a,true);Box(g,x+26,y+124,335,8,4,line,a);Box(g,x+26,y+148,282,8,4,line,a);Box(g,x+372,y+119,38,36,7,C("EFEAFC"),a);T(g,"Aa",x+379,y+125,19,accent,a,true,en);}
  Check(g,x+389,y+18,a*check);
 }
 static void Task(Graphics g,float x,float y,float a,int i){
  if(a<=0)return;string[] titles={"发布视频","回复评论","后台管理"};string[] desc={"VIDEO","COMMENTS","DASHBOARD"};
  Box(g,x+2,y+7,222,268,20,Color.FromArgb(28,23,37,60),a);Box(g,x,y,222,268,20,white,a);Border(g,x,y,222,268,20,line,a);
  Box(g,x+12,y+12,198,174,12,i==0?C("DFE9FA"):i==1?C("E5F2E9"):C("EEE8FA"),a);Box(g,x+25,y+24,172,150,8,white,a);Box(g,x+32,y+31,158,17,3,C("F1F3F7"),a);
  for(int j=0;j<3;j++)Dot(g,x+38+9*j,y+37,4,muted,a*.72f);
  if(i==0){
   Box(g,x+39,y+57,86,87,7,navy,a);using(var b=new SolidBrush(F(white,a)))g.FillPolygon(b,new PointF[]{new PointF(x+74,y+82),new PointF(x+74,y+117),new PointF(x+100,y+100)});
   Box(g,x+135,y+61,43,8,4,ink,a*.75f);for(int j=0;j<3;j++)Box(g,x+135,y+78+j*15,38,6,3,line,a);Box(g,x+40,y+153,138,12,6,accent,a);
  }else if(i==1){
   for(int j=0;j<3;j++){float yy=y+60+j*34;Dot(g,x+38,yy,19,j==1?accent:C("83B49B"),a);Box(g,x+64,yy+1,96-j*7,7,3,ink,a*.65f);Box(g,x+64,yy+13,110-j*12,5,2,line,a);}
   Box(g,x+43,y+159,125,5,2,C("C9E3D1"),a);
  }else{
   Box(g,x+37,y+57,42,106,5,navy,a);for(int j=0;j<4;j++)Box(g,x+45,y+67+j*20,26,5,2,white,a*.60f);
   Box(g,x+87,y+58,86,25,5,C("E8E3FA"),a);Box(g,x+92,y+67,43,6,3,accent,a);
   for(int j=0;j<5;j++){float h=14+(j*13)%44;Box(g,x+91+j*17,y+146-h,12,h,3,accent,a*.78f);}L(g,x+88,y+149,x+178,y+149,muted,1,a);
  }
  T(g,"0"+(i+1)+" / "+desc[i],x+16,y+198,12,muted,a,true,en);T(g,titles[i],x+16,y+222,25,ink,a,true);
 }
 static void Draw(Graphics g,float t){
  g.SmoothingMode=SmoothingMode.AntiAlias;g.TextRenderingHint=TextRenderingHint.AntiAliasGridFit;g.CompositingQuality=CompositingQuality.HighQuality;g.Clear(bg);
  for(int x=64;x<1280;x+=32)for(int y=132;y<580;y+=32)Dot(g,x,y,1.65f,Color.FromArgb(30,101,113,134));
  Box(g,48,29,146,29,14,C("EAE5FC"));Center(g,"01 / 能力落差",48,33,146,14,accent,1,true);
  T(g,"AI 的能力边界",48,66,37,ink,1,true);T(g,"CHOREOGRAPHY  /  PAIN",934,47,16,muted,1,true,en);L(g,48,116,1232,116,line,1.2f);
  float appear=P(t,.10f,.36f),shift=P(t,3.5f,.64f),exit=P(t,8.03f,.37f),alive=appear*(1-exit),down=exit*24;
  float x0=Mix(420,70,shift),y0=Mix(145,190,shift)+down+(1-appear)*14,s=Mix(1,.70f,shift);
  GraphicsState state=g.Save();g.TranslateTransform(x0,y0);g.ScaleTransform(s,s);
  Card(g,0,0,alive,true,P(t,1.2f,.25f));Card(g,0,197,alive,false,P(t,1.43f,.25f));g.Restore(state);
  float split=P(t,3.5f,.45f)*(1-exit);
  if(split>0){T(g,"已具备的能力",70,145+down,22,muted,split,true);T(g,"真实工作场景",443,145+down,22,accent,split,true);L(g,405,150+down,405,515+down,line,2,split);Dot(g,394,306+down,22,C("EAE5FC"),split);L(g,401,317+down,410,317+down,accent,2,split);L(g,407,314+down,410,317+down,accent,2,split);L(g,407,320+down,410,317+down,accent,2,split);}
  for(int i=0;i<3;i++){float p=P(t,4.2f+i*.69f,.44f);Task(g,443+i*244,190+(1-p)*24+down,p*(1-exit),i);}
  float conclusion=P(t,7.3f,.26f)*(1-exit);
  if(conclusion>0){Box(g,443,482+(1-conclusion)*10+down,710,66,15,C("EAE4FF"),conclusion);Dot(g,462,501+down,29,accent,conclusion);T(g,"!",471,502+down,20,white,conclusion,true,en);T(g,"会回答问题，不等于能完成真实任务",507,500+down,25,accent,conclusion,true);}
  float ptr=P(t,7.3f,.33f)*(1-exit);
  if(ptr>0){float px=Mix(316,363,P(t,7.3f,.5f)),py=448+down;using(var b=new SolidBrush(F(ink,ptr)))g.FillPolygon(b,new PointF[]{new PointF(px,py),new PointF(px+5,py+24),new PointF(px+12,py+16),new PointF(px+21,py+14)});}
  string caption=t<2.75f?"AI 写代码、改文档已经很强了":t<4.2f?"可是你每天真正要干的活":t<7.3f?"发视频、回评论、进后台，全在网页上":"它就是够不着";
  Center(g,caption,60,600,1160,29,ink,1,true);
  Box(g,48,669,1184,3,1.5f,line);Box(g,48,669,1184*Math.Min(1,t/8.4f),3,1.5f,accent);
  T(g,"MOTION STUDY  /  ORIGINAL DEMO",48,681,11,muted,1,true,en);T(g,t.ToString("0.0")+" / 8.4s",1152,680,13,muted,1,false,en);
 }
 public static void Render(string p){Directory.CreateDirectory(p);for(int i=0;i<252;i++){using(var bmp=new Bitmap(1280,720,PixelFormat.Format24bppRgb)){using(var g=Graphics.FromImage(bmp)){Draw(g,i/30f);}bmp.Save(Path.Combine(p,i.ToString("D4")+".png"),ImageFormat.Png);}}}
}
