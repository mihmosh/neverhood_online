"""Actual round solids controlled by a small set of cone/sausage parameters.

No source images, masks or distance fields are used here. Coordinates are logical
screen x/y and real depth z; the camera is orthographic. Cross sections are full
circles perpendicular to each solid's 3D axis, not screen-space extrusions.
"""
import numpy as np

TIP_RADIUS = .65

NAMES = ('tip_x', 'tip_y', 'base_x', 'base_y', 'head_dz', 'head_radius', 'head_power',
         'head_bend_x', 'head_bend_y', 'head_lip',
         'neck_x', 'neck_y', 'end_x', 'end_y', 'stem_dz', 'neck_radius', 'end_radius',
         'stem_power', 'stem_bend_x', 'stem_bend_y', 'end_cap')
INITIAL = [3.1, 7.3, 15, 13.8, 4, 7.2, 1,
           0, 0, .5, 15.5, 13, 23.8, 21.2, 2, 3.3, 4.6, 1, 0, 0, .35]
BOUNDS = [(2.0, 4.2), (6.1, 8.2), (12.5, 17.5), (11.5, 16.5), (1.5, 11), (4.5, 8.5), (.65, 1.4),
          (-2, 2), (-2, 2), (.15, 1.5),
          (12.5, 18.5), (10.5, 16.5), (21, 26), (18.5, 23.5), (.5, 9), (2.0, 4.5), (3.5, 5.8),
          (.55, 1.8), (-.12, .12), (-.12, .12), (.08, .65)]


def axis_basis(start, end):
    axis = end-start
    length = np.linalg.norm(axis)
    axis = axis/length
    u = np.cross(axis, [0., 0., 1.])
    u /= np.linalg.norm(u)
    v = np.cross(axis, u)
    return axis, u, v, length


def coherent_pose(vertices, junction, tip, ordinal, tail_end, amplitude=.8, fixed_radius=5.):
    """Center / left / right tail swing on one mesh; cone and joint stay locked."""
    vertices=np.asarray(vertices,dtype=float)
    if ordinal==0:
        return vertices.copy()
    junction=np.asarray(junction)
    axis=np.asarray(tail_end)-junction
    length=np.linalg.norm(axis)
    axis/=length
    along=(vertices-junction)@axis
    weight=np.clip((along-fixed_radius)/(length-fixed_radius),0,1)
    weight=weight*weight*(3-2*weight)
    weight[np.linalg.norm(vertices-junction,axis=1)<=fixed_radius]=0
    weight[np.linalg.norm(vertices-np.asarray(tip),axis=1)<=2]=0
    direction=np.array([-axis[1],axis[0],0.])
    direction/=np.linalg.norm(direction)
    sign=-1 if ordinal==1 else 1
    return vertices+sign*amplitude*weight[:,None]*direction[None,:]


def surfaces(values, sides=48, rings=20, include_faces=True, cap_segments=None):
    p = dict(zip(NAMES, values))
    theta = np.linspace(0, 2*np.pi, sides, endpoint=False)
    bodies = []
    start = np.array([p['tip_x'], p['tip_y'], 0.])
    end = np.array([p['base_x'], p['base_y'], p['head_dz']])
    axis, u, v, length = axis_basis(start, end)
    # A pulled clay ball has a spherical nose, not a mathematical needle. Dense
    # front sections resolve that real curvature even in the 1024px master.
    t = np.unique(np.r_[np.linspace(.00005, .12, max(8,rings//3)),np.linspace(.12,1,rings)])
    center = start+(end-start)*t[:, None]
    center[:, :2] += (4*t*(1-t))[:, None]*[p['head_bend_x'], p['head_bend_y']]
    cone_radius = p['head_radius']*t**p['head_power']
    distance = t*length
    radius = np.sqrt(cone_radius**2+2*TIP_RADIUS*distance*np.exp(-distance/1.4))
    # A rolled base edge and a closed back surface, rather than a sharp disk.
    for angle in np.linspace(0, np.pi/2, cap_segments or 5)[1:]:
        center = np.vstack([center, end+axis*p['head_lip']*np.sin(angle)])
        radius = np.append(radius, p['head_radius']-p['head_lip']*(1-np.cos(angle)))
    bodies.append((center, radius, u, v))

    start = np.array([p['neck_x'], p['neck_y'], p['head_dz']+.1])
    end = np.array([p['end_x'], p['end_y'], p['head_dz']+p['stem_dz']])
    axis, u, v, length = axis_basis(start, end)
    t = np.linspace(0, 1, rings)
    center = start+(end-start)*t[:, None]
    # Keep the widening sausage's centerline straight. Do not introduce a kink
    # just to chase a low-resolution alpha boundary.
    radius = p['neck_radius']+(p['end_radius']-p['neck_radius'])*t**p['stem_power']
    front_angles = np.linspace(-np.pi/2+.002, 0, cap_segments or 6)[:-1]
    front = start+axis*(p['neck_radius']*.65*np.sin(front_angles))[:, None]
    center = np.vstack([front, center])
    radius = np.r_[p['neck_radius']*np.cos(front_angles), radius]
    back_angles = np.linspace(0, np.pi/2-.002, cap_segments or 7)[1:]
    back = end+axis*(p['end_radius']*p['end_cap']*np.sin(back_angles))[:, None]
    center = np.vstack([center, back])
    radius = np.r_[radius, p['end_radius']*np.cos(back_angles)]
    bodies.append((center, radius, u, v))

    result = []
    for center, radius, u, v in bodies:
        circle = np.cos(theta)[:, None]*u+np.sin(theta)[:, None]*v
        vertices = (center[:, None, :]+radius[:, None, None]*circle[None, :, :]).reshape(-1, 3)
        faces = []
        for ring in range(len(center)-1 if include_faces else 0):
            for side in range(sides):
                following = (side+1)%sides
                faces.append((ring*sides+side, ring*sides+following,
                              (ring+1)*sides+following, (ring+1)*sides+side))
        if include_faces:
            faces += [tuple(reversed(range(sides))), tuple((len(center)-1)*sides+i for i in range(sides))]
        result.append((vertices, faces))
    return result
