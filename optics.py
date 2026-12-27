import array, sys
W,H=1748,804  # same aspect as the measured 2622x1206 screenshot
FOCAL=67.69909709692
REFERENCE_WIDTH=2622*25.4/460
REFERENCE_HEIGHT=1206*25.4/460
SPACING=68.96652173913044
CY=.6040630182421227
K1=.13518266446792046
K2=.25499882750131864
OUTER,INNER,TOP,BOTTOM=.410776972,.524576321,.389850097,.567506163

def pgm(path, pixels,w,h):
    if sys.byteorder=="little":pixels.byteswap()
    with open(path,"wb") as out:
        out.write(f"P5\n{w} {h}\n65535\n".encode())
        pixels.tofile(out)

def maps(directory,sw,sh,w=W,h=H,mode="fill"):
    # Identical mapping to the screenshot-fitted optical aperture used in Stereo Cinema.
    aspect=sw/sh
    virtual_h=(max if mode=="fill" else min)(TOP+BOTTOM,2*(max if mode=="fill" else min)(OUTER,INNER)/aspect)
    center_y=(TOP-BOTTOM)/2
    xm=array.array("H");ym=array.array("H")
    for y in range(h):
        py0=(1-(y+.5)/h-CY)*REFERENCE_HEIGHT/FOCAL
        for x in range(w):
            right_eye=x>=w/2
            cx=.5+(.5 if right_eye else -.5)*SPACING/REFERENCE_WIDTH
            px0=((x+.5)/w-cx)*REFERENCE_WIDTH/FOCAL
            r=px0*px0+py0*py0;d=1+K1*r+K2*r*r
            px,py=px0*d,py0*d
            left,right=(INNER,OUTER) if right_eye else (OUTER,INNER)
            u=px/(virtual_h*aspect)+.5
            v=.5-(py-center_y)/virtual_h
            if -left<=px<=right and -BOTTOM<=py<=TOP and 0<=u<=1 and 0<=v<=1:
                xm.append(min(sw-1,int(u*sw)));ym.append(min(sh-1,int(v*sh)))
            else:xm.append(65535);ym.append(65535)
    a,b=directory/"x.pgm",directory/"y.pgm"
    pgm(a,xm,w,h);pgm(b,ym,w,h);return a,b

